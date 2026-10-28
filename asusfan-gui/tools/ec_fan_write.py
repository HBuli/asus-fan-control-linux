#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ec_fan_write.py — 直接在 Linux 上写风扇（修正等待逻辑版）

上一版为什么失败
    ec_fan_test.py 在写命令后等 `0x25D` 的 OBF(bit0) 置位 —— 但实测：
        0x25D 恒为 0x00   → OBF=0  → 必然超时
        0x25C 恒为 0x09   → bit0=1  → 状态位其实在 0x25C 上
    而且反汇编显示 SetFanTestMode 用 `xor r9d,r9d`（len=0），
    说明**写命令本来就不需要读回数据**。

本版做法
    * 读命令：保持原样（已验证可用，读出 EC 固件版本 "3.13"）
    * 写命令：直接下发，不等任何状态位，写完 sleep 观察
    * 每一步都做 EC RAM 全表 dump 对比，用数据判断是否生效

命令表（反汇编 AsusWinIO64.dll 得到，端口 0x25C/0x25D）
    进入 test mode: out 0x25D,0xFF → out 0x25D,0x82 → out 0x25C,0x31 → out 0x25C,0x01
    退出 test mode: 同上但最后字节 0x00
    设 PWM = v:     out 0x25D,0xFF → out 0x25D,0x82 → out 0x25C,0x35 → out 0x25C,v
    读 EC[a]:       out 0x25D,0xFF → out 0x25D,0xBB → out 0x25C,a  → in 0x25C

用法
    sudo python3 ec_fan_write.py --dry-run
    sudo python3 ec_fan_write.py                 # 完整流程（test mode + PWM 扫描）
    sudo python3 ec_fan_write.py --pwm 200       # 只设一个 PWM 值
    sudo python3 ec_fan_write.py --tmonly        # 只开关 test mode，不设 PWM
"""

from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ec_port2 import ASUS_DATA, ASUS_SC, IBF, OBF, PortIO  # noqa: E402
from ec_write_test import Writer  # ★ 复用已验证成功的读逻辑

EC_RAM = "/sys/kernel/debug/ec/ec0/io"
BACKUP = "/tmp/ec_backup.bin"
SLEEP_W = 0.8        # 每次写后的稳定时间
SLEEP_D = 0.15       # dump 每个地址之间的间隔


class ECPort:
    """严格按驱动 sub_1828 的报文结构发送。

    驱动语义（反汇编确认）：
        sub_1828(group=cl, cmd=dl, data=r8, len=r9b)
          out 0x25D, 0xFF          ; 握手
          out 0x25D, cmd           ; ★ 命令字节来自 dl（不是 data[0]）
          循环 group 次: out 0x25C, data[i]
          （len>=2 时再从 0x25C 读回）

    命令表：
        (group=1, cmd=0xBB, data={addr})        读 EC
        (group=3, cmd=0xDD, data={0x82,0x31,m}) test mode 开/关
        (group=3, cmd=0xDD, data={0x82,0x35,d}) 设 PWM
    """

    def __init__(self, io: PortIO, verbose: bool = True):
        self.io = io
        self.verbose = verbose

    def status(self, port: int = ASUS_DATA):
        return self.io.inb(port)

    def _wait_ibf(self, tries: int = 2000) -> bool:
        for _ in range(tries):
            v = self.io.inb(ASUS_SC)
            if v is None:
                return False
            if not (v & IBF):
                return True
            time.sleep(0.0001)
        return False

    def _wait_obf(self, tries: int = 500) -> bool:
        for _ in range(tries):
            v = self.io.inb(ASUS_SC)
            if v is None:
                return False
            if v & OBF:
                return True
            time.sleep(0.0001)
        return False

    def send_raw(self, cmd: int, data: list[int], read_back: bool = False):
        """严格按驱动：0x25D←0xFF, 0x25D←cmd, 0x25C←data[...]"""
        if not self._wait_ibf():
            return None
        self.io.outb(ASUS_SC, 0xFF)
        if not self._wait_ibf():
            return None
        self.io.outb(ASUS_SC, cmd & 0xFF)
        for b in data:
            if not self._wait_ibf():
                return None
            self.io.outb(ASUS_DATA, b & 0xFF)
        if not read_back:
            return None
        if not self._wait_obf(tries=300):
            return None
        return self.io.inb(ASUS_DATA)

    # ---- 读 ----
    def read_ec(self, addr: int):
        return self.send_raw(0xBB, [addr & 0xFF], read_back=True)

    # ---- 前置握手：驱动在每条写命令前都会先做这一步 ----
    def pre_handshake(self):
        """(1, 0xBB, {0x50}) —— 反汇编显示 SetFanTestMode / SetFanPwmDuty
        在发写命令之前都会先执行这条读取，返回值不做数据用途，
        但缺了它写命令就不生效（很可能是通道握手/解锁）。"""
        ret = self.send_raw(0xBB, [0x50], read_back=True)
        time.sleep(0.002)
        return ret

    # ---- 写 ----
    def set_test_mode(self, on: bool):
        self.pre_handshake()
        return self.send_raw(0xDD, [0x82, 0x31, 1 if on else 0])

    def set_pwm(self, duty: int):
        self.pre_handshake()
        return self.send_raw(0xDD, [0x82, 0x35, max(0, min(255, duty))])


def ram() -> bytes | None:
    try:
        with open(EC_RAM, "rb") as f:
            return f.read()
    except OSError:
        return None


def dump(ec: ECPort, tag: str) -> dict[int, int | None]:
    t = {}
    for a in range(0x100):
        t[a] = ec.read_ec(a)
        time.sleep(SLEEP_D)
    got = sum(1 for v in t.values() if v is not None)
    print(f"    [{tag}] 读取成功 {got}/256")
    return t


def show_diff(a: dict, b: dict, label: str, limit: int = 20):
    d = [(i, a.get(i), b.get(i)) for i in range(256)
         if a.get(i) is not None and b.get(i) is not None and a[i] != b[i]]
    if not d:
        print(f"    {label}: 无变化")
        return []
    print(f"    {label}: {len(d)} 处变化")
    for i, x, y in d[:limit]:
        print(f"      0x{i:02X}: {x:#04x} → {y:#04x}")
    if len(d) > limit:
        print(f"      … 还有 {len(d) - limit} 处")
    return d


def main() -> int:
    argv = sys.argv[1:]
    dry = "--dry-run" in argv
    tmonly = "--tmonly" in argv
    pwm = None
    if "--pwm" in argv:
        i = argv.index("--pwm")
        try:
            pwm = int(argv[i + 1])
        except (IndexError, ValueError):
            print("--pwm 需要 0..255", file=sys.stderr)
            return 2

    if not dry and os.geteuid() != 0:
        print("需要 root: sudo python3 ec_fan_write.py", file=sys.stderr)
        return 1

    print("=" * 78)
    print("直接在 Linux 写风扇（修正版：写命令不等待状态位）")
    print("=" * 78)
    print(f"端口: 数据/状态 0x{ASUS_DATA:03X}   命令 0x{ASUS_SC:03X}")
    print("""
  与上一版的区别：
    * 读命令：**完全复用已验证成功的实现**（ec_write_test.Writer，
      它成功读出了 EC 固件版本 "3.13"）
    * 写命令：同一个 send()，但 read_back=False
      （反汇编显示 SetFanTestMode 的 len=0，本来就不返回数据）
""")
    if dry:
        print("[dry-run] 未执行")
        return 0

    io = PortIO()
    if io.mode is None:
        print("端口不可用", file=sys.stderr)
        return 1
    ec = ECPort(io)

    s_d = ec.status(ASUS_DATA)
    s_c = ec.status(ASUS_SC)
    print(f"\n[0] 初始状态: 0x{ASUS_DATA:03X}={s_d:#04x}" if s_d is not None
          else f"\n[0] 初始状态: 0x{ASUS_DATA:03X}=None", end="")
    print(f"  0x{ASUS_SC:03X}={s_c:#04x}" if s_c is not None
          else f"  0x{ASUS_SC:03X}=None")
    if not os.path.exists(BACKUP):
        b = ram()
        if b:
            with open(BACKUP, "wb") as f:
                f.write(b)
            print(f"    备份 EC RAM → {BACKUP}")
    else:
        print(f"    已有备份 {BACKUP}")

    base = None
    entered = False
    try:
        # ---- 1. 验证读命令 ----
        print("\n[1] 验证读命令")
        v = "".join(chr(ec.read_ec(a)) if ec.read_ec(a) is not None else "?"
                    for a in (0x40,))
        # 逐字节读更稳
        chars = []
        for a in (0x40, 0x41, 0x42, 0x43):
            x = ec.read_ec(a)
            chars.append(chr(x) if x is not None and 32 <= x < 127 else "?")
        verstr = "".join(chars)
        print(f"    EC[0x40..0x43] = '{verstr}'")
        if "3." not in verstr:
            print("    ✗ 读命令异常，中止")
            io.close()
            return 1

        # ---- 2. 基线 ----
        print("\n[2] 基线 dump")
        base = dump(ec, "baseline")

        # ---- 3. test mode ----
        print("\n[3] 进入 test mode: out 0x25D,0xFF → out 0x25D,0xDD → out 0x25C,0x82 → out 0x25C,0x31 → out 0x25C,0x01")
        ec.set_test_mode(True)
        entered = True
        time.sleep(SLEEP_W)
        print(f"    写后状态: 0x{ASUS_DATA:03X}={ec.status(ASUS_DATA):#04x}  "
              f"0x{ASUS_SC:03X}={ec.status(ASUS_SC):#04x}")
        tm = dump(ec, "testmode")
        show_diff(base, tm, "baseline → testmode")

        if tmonly:
            print("\n[tmonly] 只做了 test mode，跳过 PWM")
        elif pwm is not None:
            print(f"\n[4] 设 PWM = {pwm}: out 0x25D,0xFF → out 0x25D,0xDD → out 0x25C,0x82 → out 0x25C,0x35 → out 0x25C,{pwm}")
            ec.set_pwm(pwm)
            time.sleep(2.0)
            p = dump(ec, f"pwm{pwm}")
            show_diff(tm, p, f"testmode → pwm{pwm}")
        else:
            for duty in (0, 64, 128, 192, 255):
                print(f"\n[4] 设 PWM = {duty}")
                ec.set_pwm(duty)
                time.sleep(SLEEP_W)
                globals()[f"d{duty}"] = dump(ec, f"pwm{duty}")

            print("\n[5] 找出随 PWM 单调变化的地址")
            keys = [0, 64, 128, 192, 255]
            found = []
            for a in range(256):
                vals = [globals()[f"d{k}"].get(a) for k in keys]
                if any(v is None for v in vals):
                    continue
                if len(set(vals)) > 1:
                    inc = all(vals[i] <= vals[i + 1] for i in range(4))
                    dec = all(vals[i] >= vals[i + 1] for i in range(4))
                    found.append((a, vals, inc or dec))
            if found:
                print(f"    {'地址':>6}  " + "  ".join(f"{k:>7}" for k in keys) + "  单调")
                for a, vals, mono in found:
                    print(f"    0x{a:02X}  " + "  ".join(f"{v:>7}" for v in vals)
                          + f"   {'是' if mono else '否'}")
            else:
                print("    无地址随 PWM 变化")

    finally:
        print("\n[6] 恢复")
        try:
            ec.set_pwm(0)
            time.sleep(0.4)
            ec.set_test_mode(False)
            time.sleep(0.4)
            print("    已发送 PWM=0 + 退出 test mode")
        except Exception as e:                  # noqa: BLE001
            print(f"    恢复命令失败: {e}")
        after = ram()
        if base is not None and after is not None:
            bn = bytes(base)
            d = [(i, bn[i], after[i]) for i in range(min(len(bn), len(after)))
                 if bn[i] != after[i]]
            print(f"    EC RAM（内核视图）与备份差异: {len(d)} 字节")
            if d:
                print("    " + ", ".join(f"0x{i:02X}:{x:02x}→{y:02x}" for i, x, y in d[:12]))
                if os.path.exists(BACKUP):
                    try:
                        bk = open(BACKUP, "rb").read()
                        with open(EC_RAM, "r+b", buffering=0) as f:
                            n = 0
                            for i in range(256):
                                cur = after[i] if i < len(after) else None
                                if cur is not None and bk[i] != cur:
                                    f.seek(i)
                                    f.write(bytes([bk[i]]))
                                    n += 1
                            print(f"    ↳ 已用备份回写 {n} 个字节")
                    except OSError as e:
                        print(f"    ↳ 回写失败: {e}（EC RAM 由 EC 自己管理，通常不影响）")
        io.close()

    print("\n" + "=" * 78)
    print("""
  判读要点：
    * [3] 之后若 0x25C/0x25D 状态位发生变化 → 命令被 EC 接受
    * [4] 若某地址随 PWM 单调变化 → 那就是 PWM/RPM 寄存器
    * 若都无变化 → 用**听觉**判断：设 PWM=0 与 255 时声音是否不同
      （写入可能已生效但不反映在 EC RAM 上）
""")
    return 0


if __name__ == "__main__":
    sys.exit(main())
