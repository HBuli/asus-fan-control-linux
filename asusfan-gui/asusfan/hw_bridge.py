#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
asusfan/hw_bridge.py — 通过 EC 桥接服务控制风扇（Linux 原生方案）

背景（本机 Zenbook UM5302TA 实测得出）
    ASUS 的 AsusSAIO 驱动用 I/O 端口 0x25C/0x25D 提供一套**逻辑命令接口**
    （不是 EC RAM，也不是 WMI）。命令格式：

        out 0x25D, 0xFF          ; 握手
        out 0x25D, cmd           ; 0xBB = 读信息区；0xDD = 寄存器读写
        out 0x25C, data[...]     ; 参数（个数 = group）

    其中 0xDD 的 data 是 {rw, reg, arg}，rw 的 bit7 表示读写：
        0x02 = 读，0x82 = 写

实测有效的命令表（全部在 Linux 上用 I/O 端口验证通过）
    读 CPU 温度      (3, 0xDD, {0x02, 0x00, 0x00}) → °C
    读风扇数量       (3, 0xDD, {0x02, 0x30, 0x00}) → 1
    读 test mode     (3, 0xDD, {0x02, 0x31, 0x00}) → 0/1
    读 RPM 低字节    (3, 0xDD, {0x02, 0x33, 0x00})
    读 RPM 高字节    (3, 0xDD, {0x02, 0x34, 0x00})   → RPM = hi*256 + lo
    开/关 test mode  (3, 0xDD, {0x82, 0x31, 0|1})
    设 PWM           (3, 0xDD, {0x82, 0x35, 0..255})
    读 EC 固件版本   (1, 0xBB, {addr})

PWM → RPM 标定（实测，室温 ~25°C，机器空闲）
    PWM   0 →    0 RPM      PWM 120 → 2151 RPM
    PWM  20 →    0 RPM      PWM 180 → 2793 RPM
    PWM  40 →  709 RPM      PWM 240 → 3291 RPM
    PWM  64 → 1266 RPM      PWM 255 → 3385 RPM
    PWM  90 → 1747 RPM
    → PWM < ~35 时风扇不转（启动阈值）；<1% 视为停转

安全要点
    * 手动控制必须**保持 test mode 开启**，否则 EC 会接管
    * 退出（进程结束/用户切换自动）必须写 PWM 并关闭 test mode，交还 EC
"""

from __future__ import annotations

import json
import logging
import os
import socket
import time
from typing import Optional

LOG = logging.getLogger("asusfan.hw_bridge")

DEFAULT_BRIDGE_SOCK = "/run/ecbridge.sock"

# 命令常量
CMD_INFO = 0xBB          # 读信息区
CMD_REG = 0xDD           # 寄存器读写
RW_READ = 0x02
RW_WRITE = 0x82

REG_TEMP = 0x00          # CPU 温度
REG_FAN_COUNT = 0x30
REG_TESTMODE = 0x31
REG_RPM_LO = 0x33
REG_RPM_HI = 0x34
REG_PWM = 0x35           # 写 PWM

PWM_MIN_SPIN = 35        # 实测低于此值风扇不转


class BridgeClient:
    """与 ec_bridge 服务通信（socket 权限 0666，不需要 root）。"""

    def __init__(self, sock: str = DEFAULT_BRIDGE_SOCK, timeout: float = 30.0):
        self.sock = sock
        self.timeout = timeout
        self._cache: dict = {}

    def call(self, req: dict) -> dict:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(self.timeout)
                s.connect(self.sock)
                s.sendall((json.dumps(req) + "\n").encode())
                data = b""
                while not data.endswith(b"\n"):
                    chunk = s.recv(1 << 20)
                    if not chunk:
                        break
                    data += chunk
            return json.loads(data.decode() or "{}")
        except OSError as e:
            return {"ok": False, "why": f"bridge 不可用: {e}"}

    # ---- 底层 ----
    def raw(self, cmd: int, data: list[int], read_back: bool = False):
        r = self.call({"cmd": "raw", "byte": cmd, "data": data, "read_back": read_back})
        return r.get("value") if r.get("ok") else None

    def read_reg(self, reg: int) -> Optional[int]:
        return self.raw(CMD_REG, [RW_READ, reg & 0xFF, 0x00], read_back=True)

    def write_reg(self, reg: int, val: int) -> bool:
        r = self.call({"cmd": "raw", "byte": CMD_REG,
                       "data": [RW_WRITE, reg & 0xFF, val & 0xFF]})
        return bool(r.get("ok"))

    # ---- 高层 ----
    def ping(self) -> bool:
        return bool(self.call({"cmd": "ping"}).get("ok"))

    def cpu_temp(self) -> Optional[int]:
        return self.read_reg(REG_TEMP)

    def fan_count(self) -> Optional[int]:
        return self.read_reg(REG_FAN_COUNT)

    def test_mode(self) -> Optional[int]:
        return self.read_reg(REG_TESTMODE)

    def set_test_mode(self, on: bool) -> bool:
        return self.write_reg(REG_TESTMODE, 1 if on else 0)

    def rpm(self) -> Optional[int]:
        lo = self.read_reg(REG_RPM_LO)
        hi = self.read_reg(REG_RPM_HI)
        if lo is None or hi is None:
            return None
        return (hi & 0xFF) * 256 + (lo & 0xFF)

    def set_pwm_raw(self, duty: int) -> bool:
        return self.write_reg(REG_PWM, max(0, min(255, int(duty))))

    def firmware(self) -> str:
        out = []
        for a in (0x40, 0x41, 0x42, 0x43):
            v = self.raw(CMD_INFO, [a], read_back=True)
            if v is None:
                break
            out.append(chr(v) if 32 <= v < 127 else "?")
        return "".join(out)


# ---------------------------------------------------------------------------
# 适配 asusfan 的 FanBackend 接口
# ---------------------------------------------------------------------------
def _import_backend_base():
    """尽量复用 asusfan.hw.FanBackend；独立运行时退化为本地定义。"""
    try:
        from .hw import FanBackend  # type: ignore
        return FanBackend
    except Exception:                           # noqa: BLE001
        class FanBackend:                       # type: ignore
            name = "none"
            max_raw = 255
            writable = False
            source = "-"
            note = ""

            def describe(self):
                return {"backend": self.name, "writable": self.writable,
                        "source": self.source, "max_raw": self.max_raw,
                        "note": self.note}
        return FanBackend


class EcBridgeBackend(_import_backend_base()):
    """通过 ec_bridge 服务控制风扇。

    这是本机唯一真正有效的方案：绕过 ACPI/WMI，直接走 ASUS 私有端口命令接口。
    """
    name = "ec-bridge"
    max_raw = 255

    def __init__(self, sock: str = DEFAULT_BRIDGE_SOCK):
        self.client = BridgeClient(sock)
        self.source = f"ec_bridge @ {sock}"
        self.note = ""
        self.writable = False
        self._testmode_on = False
        self._last_pwm: Optional[int] = None

        if not self.client.ping():
            self.note = f"桥接服务未运行（{sock}）"
            LOG.info("EC bridge 不可用: %s", self.note)
            return
        fw = self.client.firmware()
        fc = self.client.fan_count()
        if fc is None:
            self.note = "桥接已连接但读不到风扇数量"
            return
        self.writable = True
        self.note = f"EC 固件 {fw}，风扇数 {fc}，test mode={self.client.test_mode()}"
        LOG.info("EC bridge 后端可用: %s", self.note)

    # ---- 接口 ----
    def read_percent(self) -> Optional[int]:
        """把当前 RPM 折算成 0..100% 的等效百分比。

        用实测标定曲线反查：PWM→RPM 近似单调，这里给出等效 PWM 百分比。
        注意：读的是真实 RPM，不是我们写入的 PWM（EC 可能已接管）。
        """
        r = self.client.rpm()
        if r is None:
            return None
        if r <= 0:
            return 0
        # 粗略反查：RPM 3385@PWM255, 2793@180, 2151@120, 1266@64, 709@40
        # 用分段线性近似
        table = [(0, 0), (709, 40), (1266, 64), (1747, 90),
                 (2151, 120), (2793, 180), (3291, 240), (3385, 255)]
        if r >= table[-1][0]:
            pwm = 255
        else:
            pwm = 0
            for i in range(1, len(table)):
                r0, p0 = table[i - 1]
                r1, p1 = table[i]
                if r0 <= r <= r1:
                    pwm = p0 + (p1 - p0) * (r - r0) / max(1, r1 - r0)
                    break
        return round(pwm * 100 / 255)

    def read_rpm(self) -> Optional[int]:
        """真实转速（RPM）—— 这是本方案相对其它后端最大的优势。"""
        return self.client.rpm()

    def read_temp(self) -> Optional[int]:
        return self.client.cpu_temp()

    def write_percent(self, percent: int) -> bool:
        """写入 PWM。percent 0..100 → duty 0..255。

        首次写入会自动开启 test mode（否则 EC 会忽略 PWM）。
        """
        pct = max(0, min(100, int(percent)))
        # 任何明确写入（含 0%）都必须保证 test mode 打开，
        # 否则 EC 会忽略 PWM —— 实测写 0% 却不停转就是这个原因。
        if not self._testmode_on:
            if not self.client.set_test_mode(True):
                LOG.error("无法开启 test mode")
                return False
            self._testmode_on = True
            time.sleep(0.05)
        duty = round(pct * 255 / 100)
        # 避免"想要低速但低于启动阈值导致停转"：1..10% 映射到启动阈值附近
        if 0 < pct < 15:
            duty = max(duty, PWM_MIN_SPIN)
        ok = self.client.set_pwm_raw(duty)
        if ok:
            self._last_pwm = duty
        else:
            LOG.error("写 PWM %d 失败", duty)
        return ok

    def set_auto(self) -> bool:
        """交还 EC 自动控制：先写 PWM=0，再退出 test mode。"""
        try:
            self.client.set_pwm_raw(0)
            time.sleep(0.05)
            ok = self.client.set_test_mode(False)
            self._testmode_on = False
            self._last_pwm = None
            return ok
        except Exception:                       # noqa: BLE001
            return False

    def describe(self) -> dict:
        d = super().describe()
        d["rpm"] = self.client.rpm()
        d["temp"] = self.client.cpu_temp()
        d["test_mode"] = self.client.test_mode()
        return d


# ---------------------------------------------------------------------------
def main() -> int:
    """自测：读温度/RPM/固件，做一次 PWM 扫描并打印 RPM 映射。"""
    import argparse
    ap = argparse.ArgumentParser(description="EC bridge 后端自测")
    ap.add_argument("--sock", default=DEFAULT_BRIDGE_SOCK)
    ap.add_argument("--sweep", action="store_true", help="做 PWM→RPM 扫描")
    ap.add_argument("--duty", type=int, help="只设一个 PWM 值并观察")
    ap.add_argument("--restore", action="store_true", help="恢复自动控制后退出")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)-7s %(message)s")
    be = EcBridgeBackend(args.sock)
    print("后端:", json.dumps(be.describe(), ensure_ascii=False, indent=2))
    if not be.writable:
        return 1

    print(f"\n温度={be.read_temp()}°C  RPM={be.read_rpm()}  固件={be.client.firmware()}")

    try:
        if args.duty is not None:
            print(f"\n设 PWM={args.duty} ({round(args.duty*100/255)}%)")
            be.client.set_test_mode(True)      # ★ 必须先开 test mode
            time.sleep(0.1)
            be.client.set_pwm_raw(args.duty)
            for i in range(6):
                time.sleep(1)
                print(f"  t={i+1}s  RPM={be.read_rpm()}  温度={be.read_temp()}")
        elif args.sweep:
            print(f"\n{'PWM':>5} {'%':>5} {'RPM':>7} {'温度':>6}")
            be.client.set_test_mode(True)      # ★ 钥匙：不开它 PWM 无效
            time.sleep(0.1)
            print(f"  test mode = {be.client.test_mode()}")
            for d in (0, 40, 64, 90, 120, 180, 240, 255):
                be.client.set_pwm_raw(d)
                time.sleep(3.5)
                print(f"{d:>5} {round(d*100/255):>5} {be.read_rpm():>7} {be.read_temp():>6}")
    finally:
        if args.restore or args.sweep or args.duty is not None:
            be.set_auto()
            time.sleep(0.5)
            print(f"\n已恢复自动控制: test mode={be.client.test_mode()} RPM={be.read_rpm()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
