#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
asusfan/ec_direct.py — 底层 EC 寄存器读写封装（自包含）

本模块把「与硬件对话」的全部逻辑封在一处，上层 GUI / CLI 不必关心细节。

硬件协议（ASUS 私有 I/O 端口 0x25C / 0x25D）
    这不是 EC RAM，也不是 WMI/ACPI，而是 ASUS 的 AsusSAIO 驱动提供的
    一层"逻辑寄存器"接口。报文格式（反汇编 AsusSAIO.sys 的 sub_1828 得出）：

        out 0x25D, 0xFF            ; 握手
        out 0x25D, cmd             ; 命令字节
        out 0x25C, data[0..n]      ; 参数（个数 = group）
        （需要返回时）in 0x25C     ; 读回结果

    命令字节：
        0xBB  读信息区（机型串、固件版本…）
        0xDD  寄存器读写，data = {rw, reg, arg}，rw 的 bit7 表示方向：
                0x02 = 读   0x82 = 写

实测有效的寄存器（本机 Zenbook UM5302TA / EC 固件 3.13 上逐条验证）
    0x00  读 CPU 温度（°C）
    0x30  读风扇数量
    0x31  读/写 fan test mode（0=关 1=开）★ 写 PWM 前必须先开
    0x33  读转速低字节
    0x34  读转速高字节          → RPM = 0x34*256 + 0x33
    0x35  写 PWM（0..255）

三条访问通道（自动选择，按优先级）
    direct  直接执行 in/out 指令（需要 root 或 CAP_SYS_RAWIO）
    devport 经 /dev/port（需要 root）
    bridge  经 ec_bridge 服务的 unix socket（普通用户即可，推荐）
"""

from __future__ import annotations

import ctypes
import json
import logging
import mmap
import os
import socket
import time
from typing import Optional

LOG = logging.getLogger("asusfan.ec_direct")

# ---------------------------------------------------------------- 端口与寄存器
PORT_DATA = 0x25C          # 数据端口
PORT_CMD = 0x25D           # 命令/状态端口

CMD_INFO = 0xBB            # 读信息区
CMD_REG = 0xDD             # 寄存器读写
RW_READ = 0x02
RW_WRITE = 0x82

REG_TEMP = 0x00            # CPU 温度
REG_FAN_COUNT = 0x30
REG_TESTMODE = 0x31
REG_RPM_LO = 0x33
REG_RPM_HI = 0x34
REG_PWM = 0x35

PWM_MIN_SPIN = 35          # 实测低于此 PWM 风扇不转

# 状态位（0x25D 是命令/状态口）
ST_OBF = 0x01              # 输出缓冲有数据可读（bit0）
ST_IBF = 0x02              # 输入缓冲忙，不要写（bit1）

DEFAULT_BRIDGE_SOCK = "/run/ecbridge.sock"
DEV_PORT = "/dev/port"


# ===========================================================================
# 通道 1/2：直接端口 I/O
# ===========================================================================
class _RawPortIO:
    """直接访问 I/O 端口：优先 iopl(3) 内联指令，退化到 /dev/port。"""

    def __init__(self):
        self.mode: Optional[str] = None
        self.fd: Optional[int] = None
        self._buf_in = None      # ★ 必须持有引用，否则 mmap 被 GC 后段错误
        self._buf_out = None
        self._inb = None
        self._outb = None
        self._try_iopl()
        if self.mode is None:
            self._try_devport()

    def _try_iopl(self):
        try:
            libc = ctypes.CDLL("libc.so.6", use_errno=True)
            if libc.iopl(3) != 0:
                return
        except Exception:                       # noqa: BLE001
            return
        # in  al, dx : mov eax,edi / mov edx,eax / in al,dx / movzx eax,al / ret
        code_in = bytes([0x89, 0xF8, 0x89, 0xC2, 0xEC, 0x0F, 0xB6, 0xC0, 0xC3])
        # out dx, al : mov eax,edi / mov edx,eax / mov eax,esi / out dx,al / ret
        code_out = bytes([0x89, 0xF8, 0x89, 0xC2, 0x89, 0xF0, 0xEE, 0xC3])
        try:
            self._buf_in = mmap.mmap(
                -1, len(code_in), prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC)
            self._buf_in.write(code_in)
            self._buf_out = mmap.mmap(
                -1, len(code_out), prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC)
            self._buf_out.write(code_out)
            self._inb = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int)(
                ctypes.addressof(ctypes.c_char.from_buffer(self._buf_in)))
            self._outb = ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.c_int)(
                ctypes.addressof(ctypes.c_char.from_buffer(self._buf_out)))
            self.mode = "direct"
        except Exception:                       # noqa: BLE001
            self._buf_in = self._buf_out = None

    def _try_devport(self):
        try:
            self.fd = os.open(DEV_PORT, os.O_RDWR)
            self.mode = "devport"
        except OSError:
            self.mode = None

    def inb(self, port: int) -> Optional[int]:
        if self.mode == "direct" and self._inb is not None:
            return self._inb(port)
        if self.mode == "devport" and self.fd is not None:
            try:
                os.lseek(self.fd, port, os.SEEK_SET)
                b = os.read(self.fd, 1)
                return b[0] if b else None
            except OSError:
                return None
        return None

    def outb(self, port: int, val: int) -> bool:
        if self.mode == "direct" and self._outb is not None:
            self._outb(port, val & 0xFF)
            return True
        if self.mode == "devport" and self.fd is not None:
            try:
                os.lseek(self.fd, port, os.SEEK_SET)
                os.write(self.fd, bytes([val & 0xFF]))
                return True
            except OSError:
                return False
        return False

    def close(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


# ===========================================================================
# 通道 3：ec_bridge 服务（socket）
# ===========================================================================
class _BridgeIO:
    def __init__(self, sock_path: str = DEFAULT_BRIDGE_SOCK, timeout: float = 10.0):
        self.sock_path = sock_path
        self.timeout = timeout
        self.mode = "bridge"

    def _call(self, req: dict) -> dict:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(self.timeout)
                s.connect(self.sock_path)
                s.sendall((json.dumps(req) + "\n").encode())
                data = b""
                while not data.endswith(b"\n"):
                    chunk = s.recv(1 << 20)
                    if not chunk:
                        break
                    data += chunk
            return json.loads(data.decode() or "{}")
        except OSError as e:
            return {"ok": False, "why": str(e)}

    def available(self) -> bool:
        return bool(self._call({"cmd": "ping"}).get("ok"))

    # 统一成与 _RawPortIO 类似的操作原语（bridge 侧已封装协议）
    def send(self, cmd: int, data: list[int], read_back: bool = False):
        r = self._call({"cmd": "raw", "byte": cmd, "data": data,
                        "read_back": read_back})
        return r.get("value") if r.get("ok") else None

    def close(self):
        pass


# ===========================================================================
# 对外统一访问对象
# ===========================================================================
class EcAccess:
    """EC 寄存器访问入口。上层只用这一层，不必关心走哪条通道。

    >>> ec = EcAccess()
    >>> ec.open()
    >>> ec.cpu_temp(), ec.rpm(), ec.firmware()
    (47, 1620, '3.13')
    >>> ec.set_pwm(120)          # 自动先开 test mode
    """

    def __init__(self, bridge_sock: str = DEFAULT_BRIDGE_SOCK,
                 prefer: Optional[str] = None, on_demand_testmode: bool = True):
        self.bridge_sock = bridge_sock
        self.prefer = prefer                    # "direct" | "devport" | "bridge"
        self.on_demand_testmode = on_demand_testmode
        self.channel: Optional[str] = None
        self._raw: Optional[_RawPortIO] = None
        self._br: Optional[_BridgeIO] = None
        self._testmode_on = False
        self._last_error = ""

    # ---------------- 建立连接 ----------------
    def open(self) -> bool:
        """按优先级尝试各通道，成功后 self.channel 表示实际通道。"""
        order = [self.prefer] if self.prefer else ["direct", "devport", "bridge"]
        for ch in order:
            if ch == "direct":
                raw = _RawPortIO()
                if raw.mode == "direct":
                    self._raw, self.channel = raw, "direct"
                    return True
                raw.close()
            elif ch == "devport":
                raw = _RawPortIO()
                if raw.mode == "devport":
                    self._raw, self.channel = raw, "devport"
                    return True
                raw.close()
            elif ch == "bridge":
                br = _BridgeIO(self.bridge_sock)
                if br.available():
                    self._br, self.channel = br, "bridge"
                    return True
        self._last_error = (f"无可用通道（direct/devport 需要 root 或 CAP_SYS_RAWIO；"
                            f"bridge 需要 ec-bridge 服务在 {self.bridge_sock}）")
        return False

    @property
    def ok(self) -> bool:
        return self.channel is not None

    @property
    def last_error(self) -> str:
        return self._last_error

    def close(self):
        if self._raw:
            self._raw.close()
        if self._br:
            self._br.close()
        self.channel = None

    # ---------------- 报文收发 ----------------
    def _wait(self, port: int, mask: int, want_set: bool, tries: int = 2000) -> bool:
        for _ in range(tries):
            v = self._raw.inb(port)
            if v is None:
                return False
            if bool(v & mask) == want_set:
                return True
            time.sleep(0.0001)
        return False

    def send_raw(self, cmd: int, data: list[int], read_back: bool = False):
        """发送一条原始报文并（可选）读回一个字节。"""
        if self.channel == "bridge":
            return self._br.send(cmd, data, read_back)
        if self._raw is None:
            return None
        if not self._wait(PORT_CMD, ST_IBF, False):
            return None
        self._raw.outb(PORT_CMD, 0xFF)
        if not self._wait(PORT_CMD, ST_IBF, False):
            return None
        self._raw.outb(PORT_CMD, cmd & 0xFF)
        for b in data:
            if not self._wait(PORT_CMD, ST_IBF, False):
                return None
            self._raw.outb(PORT_DATA, b & 0xFF)
        if not read_back:
            return None
        if not self._wait(PORT_CMD, ST_OBF, True, tries=400):
            return None
        return self._raw.inb(PORT_DATA)

    # ---------------- 寄存器读写 ----------------
    def read_reg(self, reg: int) -> Optional[int]:
        return self.send_raw(CMD_REG, [RW_READ, reg & 0xFF, 0x00], read_back=True)

    def write_reg(self, reg: int, val: int) -> bool:
        """写寄存器。

        协议规定写命令（rw=0x82）不返回数据，因此"报文成功发出"即视为成功。
        需要确认时用 read_reg() 复核（例如 test mode 可以读回 0x31 校验）。
        """
        if not self.ok:
            return False
        self.send_raw(CMD_REG, [RW_WRITE, reg & 0xFF, val & 0xFF])
        return True

    def read_info(self, addr: int) -> Optional[int]:
        return self.send_raw(CMD_INFO, [addr & 0xFF], read_back=True)

    # ---------------- 高层语义 ----------------
    def cpu_temp(self) -> Optional[int]:
        return self.read_reg(REG_TEMP)

    def fan_count(self) -> Optional[int]:
        return self.read_reg(REG_FAN_COUNT)

    def rpm(self) -> Optional[int]:
        lo = self.read_reg(REG_RPM_LO)
        hi = self.read_reg(REG_RPM_HI)
        if lo is None or hi is None:
            return None
        return (hi & 0xFF) * 256 + (lo & 0xFF)

    def test_mode(self) -> Optional[int]:
        return self.read_reg(REG_TESTMODE)

    def set_test_mode(self, on: bool) -> bool:
        ok = self.write_reg(REG_TESTMODE, 1 if on else 0)
        if ok:
            self._testmode_on = bool(on)
        return ok

    def set_pwm(self, duty: int) -> bool:
        """写 PWM（0..255）。除非 on_demand_testmode=False，否则自动先开 test mode。"""
        duty = max(0, min(255, int(duty)))
        if self.on_demand_testmode and not self._testmode_on:
            if not self.set_test_mode(True):
                return False
            time.sleep(0.05)
        return self.write_reg(REG_PWM, duty)

    def set_percent(self, percent: int) -> bool:
        """按百分比（0..100）写 PWM。1..15% 会抬到启动阈值，避免"想低速却停转"。"""
        pct = max(0, min(100, int(percent)))
        duty = round(pct * 255 / 100)
        if 0 < pct < 15:
            duty = max(duty, PWM_MIN_SPIN)
        return self.set_pwm(duty)

    def release_auto(self) -> bool:
        """交还 EC 自动控制：先写 PWM=0，再退出 test mode。"""
        try:
            self.set_pwm(0)
            time.sleep(0.05)
            ok = self.set_test_mode(False)
            self._testmode_on = False
            return ok
        except Exception:                       # noqa: BLE001
            return False

    def firmware(self) -> str:
        out = []
        for a in (0x40, 0x41, 0x42, 0x43):
            v = self.read_info(a)
            if v is None:
                break
            out.append(chr(v) if 32 <= v < 127 else "?")
        return "".join(out)

    def machine_name(self) -> str:
        """信息区 0x20 起是机型串（如 UM5302YA.03.13）。"""
        out = []
        for a in range(0x20, 0x30):
            v = self.read_info(a)
            if v is None or v == 0:
                break
            out.append(chr(v) if 32 <= v < 127 else "")
        return "".join(out)

    # ---------------- PWM ↔ RPM 标定（本机实测，用于显示与反查）----------------
    # 实测：PWM 0→0、40→709、64→1266、90→1747、120→2151、180→2793、240→3291、255→3385
    CALIB = [(0, 0), (40, 709), (64, 1266), (90, 1747),
             (120, 2151), (180, 2793), (240, 3291), (255, 3385)]

    @classmethod
    def pwm_from_rpm(cls, rpm: Optional[int]) -> Optional[int]:
        """用标定表把 RPM 反查成等效 PWM（0..255）。"""
        if rpm is None:
            return None
        if rpm <= 0:
            return 0
        if rpm >= cls.CALIB[-1][1]:
            return 255
        for i in range(1, len(cls.CALIB)):
            r0, p0 = cls.CALIB[i - 1]
            r1, p1 = cls.CALIB[i]
            if r0 <= rpm <= r1:
                return round(p0 + (p1 - p0) * (rpm - r0) / max(1, r1 - r0))
        return 255

    @classmethod
    def percent_from_rpm(cls, rpm: Optional[int]) -> Optional[int]:
        pwm = cls.pwm_from_rpm(rpm)
        return None if pwm is None else round(pwm * 100 / 255)

    def describe(self) -> dict:
        return {
            "channel": self.channel,
            "firmware": self.firmware() if self.ok else None,
            "machine": self.machine_name() if self.ok else None,
            "fan_count": self.fan_count() if self.ok else None,
            "test_mode": self.test_mode() if self.ok else None,
        }


# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="EC 寄存器访问自测")
    ap.add_argument("--bridge", default=DEFAULT_BRIDGE_SOCK)
    ap.add_argument("--prefer", choices=["direct", "devport", "bridge"])
    ap.add_argument("--pwm", type=int, help="写 PWM 后观察（会自动恢复）")
    ap.add_argument("--sweep", action="store_true", help="PWM→RPM 扫描")
    a = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)-7s %(message)s")
    ec = EcAccess(bridge_sock=a.bridge, prefer=a.prefer)
    if not ec.open():
        print("打开失败:", ec.last_error)
        raise SystemExit(1)
    print("通道:", ec.channel)
    print("信息:", json.dumps(ec.describe(), ensure_ascii=False, indent=2))
    print(f"温度={ec.cpu_temp()}°C  RPM={ec.rpm()}")

    if a.sweep:
        print(f"\n{'PWM':>5} {'%':>5} {'RPM':>7}")
        ec.set_test_mode(True)
        try:
            for d in (0, 40, 64, 90, 120, 180, 240, 255):
                ec.set_pwm(d)
                time.sleep(3.5)
                print(f"{d:>5} {round(d*100/255):>5} {ec.rpm():>7}")
        finally:
            ec.release_auto()
    elif a.pwm is not None:
        ec.set_pwm(a.pwm)
        for i in range(6):
            time.sleep(1)
            print(f"  t={i+1}s RPM={ec.rpm()} 温度={ec.cpu_temp()}")
        ec.release_auto()
    ec.close()
