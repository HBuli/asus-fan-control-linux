#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ec_port2.py — 验证 ASUS 私有端口 0x25C/0x25D（反汇编确认的真实端口）

依据（反汇编 AsusSAIO.sys 得到）
    sub_1828（IOCTL 命令分发器）里对 0x25C/0x25D 的完整操作序列：

        mov  edx, 0x25c            ; 数据端口
        call sub_1734              ; 等 OBF（重试 ≤1000，延时 100）
        cmp  eax, 0x102            ; 0x102 = 超时
        mov  edx, 0x25d
        mov  cl, 0xff
        call sub_1bcc              ; out 0x25D, 0xff
        mov  cl, [rsp+0x78]        ; ← data[] 第 1 字节（EC 命令，如 0x82）
        mov  edx, 0x25d
        call sub_1bcc              ; out 0x25D, cmd
        mov  cl, [rax+r13]         ; ← data[] 第 2 字节（参数，如 0x35）
        lea  r8d, [rdx-0x1]        ; → 0x25C
        call sub_1bcc              ; out 0x25C, arg
        mov  edx, 0x25c
        call sub_1a70              ; in 0x25C → 结果

    即：**命令字节写 0x25D，数据字节写 0x25C，结果从 0x25C 读**
    （与内核 acpi_ec 的 0x66/0x62 语义相同，只是端口号不同）

本脚本做什么
    L1  读 0x25D 状态（看是否有设备响应、是否 0xFF）
    L2  用标准 EC 协议（命令 0x80 + 地址）从 0x25C/0x25D 读 EC RAM，
        与内核 ec_sys 逐字节交叉验证 → 判断这对端口能否读同一个 EC
    L3  （--pwm）尝试复现 Windows 的写序列：out 0x25D=0x82, out 0x25C=0x35, ...
        —— 需要 --pwm 显式开启

用法
    sudo python3 ec_port2.py                # 只做 L1 + L2（安全）
    sudo python3 ec_port2.py --pwm 120      # 危险：尝试写入
"""

from __future__ import annotations

import ctypes
import mmap
import os
import sys
import time

DEVPORT = "/dev/port"
EC_RAM = "/sys/kernel/debug/ec/ec0/io"

# ASUS 私有端口（反汇编确认）
ASUS_DATA = 0x25C
ASUS_SC = 0x25D
# 内核 acpi_ec 端口（对照）
ACPI_DATA = 0x62
ACPI_SC = 0x66

OBF = 0x01
IBF = 0x02
TIMEOUT_MARK = 0x102      # 驱动里的超时标志

libc = ctypes.CDLL("libc.so.6", use_errno=True)


class PortIO:
    """优先 /dev/port（内核代理，安全）；不可用时退化为 iopl(3)。"""

    def __init__(self):
        self.mode = None
        self.fd = None
        self._inb = None
        self._outb = None
        self._buf_in = None      # ★ 必须保留引用，否则 GC 后 segfault
        self._buf_out = None
        self._try_devport()
        if self.mode is None:
            self._try_iopl()

    def _try_devport(self):
        try:
            self.fd = os.open(DEVPORT, os.O_RDWR)
            self.mode = "devport"
        except OSError:
            self.mode = None

    def _try_iopl(self):
        try:
            if libc.iopl(3) != 0:
                return
        except Exception:                       # noqa: BLE001
            return
        code_in = bytes([0x89, 0xF8, 0x89, 0xC2, 0xEC, 0x0F, 0xB6, 0xC0, 0xC3])
        code_out = bytes([0x89, 0xF8, 0x89, 0xC2, 0x89, 0xF0, 0xEE, 0xC3])
        try:
            self._buf_in = mmap.mmap(-1, len(code_in),
                                     prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC)
            self._buf_in.write(code_in)
            self._buf_out = mmap.mmap(-1, len(code_out),
                                      prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC)
            self._buf_out.write(code_out)
            self._inb = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int)(
                ctypes.addressof(ctypes.c_char.from_buffer(self._buf_in)))
            self._outb = ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.c_int)(
                ctypes.addressof(ctypes.c_char.from_buffer(self._buf_out)))
            self.mode = "iopl"
        except Exception:                       # noqa: BLE001
            self._buf_in = self._buf_out = None

    def inb(self, port: int):
        if self.mode == "devport":
            try:
                os.lseek(self.fd, port, os.SEEK_SET)
                b = os.read(self.fd, 1)
                return b[0] if b else None
            except OSError:
                return None
        if self.mode == "iopl" and self._inb is not None:
            return self._inb(port)
        return None

    def outb(self, port: int, val: int) -> bool:
        if self.mode == "devport":
            try:
                os.lseek(self.fd, port, os.SEEK_SET)
                os.write(self.fd, bytes([val & 0xFF]))
                return True
            except OSError:
                return False
        if self.mode == "iopl" and self._outb is not None:
            self._outb(port, val & 0xFF)
            return True
        return False

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


class EcPort:
    """按驱动的语义访问 EC：命令写 SC，数据写 DATA，结果从 DATA 读。"""

    def __init__(self, io: PortIO, data: int, sc: int, name: str = ""):
        self.io = io
        self.DATA = data
        self.SC = sc
        self.name = name or f"0x{data:03X}/0x{sc:03X}"

    def _wait(self, want_obf: bool, tries: int = 1000, delay: float = 0.0001) -> bool:
        for _ in range(tries):
            v = self.io.inb(self.SC)
            if v is None:
                return False
            if want_obf:
                if v & OBF:
                    return True
            else:
                if not (v & IBF):
                    return True
            time.sleep(delay)
        return False

    def read_ram(self, addr: int):
        """标准 EC 读：out SC,0x80 → out DATA,addr → in DATA"""
        if not self._wait(False):
            return None
        if not self.io.outb(self.SC, 0x80):
            return None
        if not self._wait(False):
            return None
        if not self.io.outb(self.DATA, addr & 0xFF):
            return None
        if not self._wait(True):
            return None
        return self.io.inb(self.DATA)

    def raw_cmd(self, cmd: int, arg: int | None = None, read_back: bool = True):
        """按驱动语义发一条命令：out SC,cmd [+ out DATA,arg] → in DATA"""
        if not self._wait(False):
            return None, "wait-ibf-timeout"
        self.io.outb(self.SC, cmd)
        if arg is not None:
            if not self._wait(False):
                return None, "wait-ibf-timeout-2"
            self.io.outb(self.DATA, arg & 0xFF)
        if not read_back:
            return None, "no-read"
        if not self._wait(True, tries=200):
            return None, "wait-obf-timeout"
        return self.io.inb(self.DATA), "ok"


def ec_ram_ref():
    try:
        with open(EC_RAM, "rb") as f:
            return f.read()
    except OSError:
        return None


def main() -> int:
    argv = sys.argv[1:]
    pwm = None
    if "--pwm" in argv:
        i = argv.index("--pwm")
        try:
            pwm = int(argv[i + 1])
        except (IndexError, ValueError):
            print("--pwm 需要 0..255", file=sys.stderr)
            return 2

    if os.geteuid() != 0:
        print("需要 root: sudo python3 ec_port2.py", file=sys.stderr)
        return 1

    print("=" * 76)
    print("验证 ASUS 私有端口 0x25C/0x25D（反汇编 AsusSAIO.sys 确认的真实端口）")
    print("=" * 76)

    io = PortIO()
    print(f"\n[0] 端口访问方式: {io.mode or '不可用'}")
    if io.mode is None:
        print("  ✗ iopl 与 /dev/port 都不可用")
        return 1

    ec = EcPort(io, ASUS_DATA, ASUS_SC, "ASUS 0x25C/0x25D")
    ref = ec_ram_ref()

    # ---- L1: 状态端口 ----
    print(f"\n[L1] 读状态端口 0x{ASUS_SC:03X} × 10")
    vals = []
    for i in range(10):
        v = io.inb(ASUS_SC)
        vals.append(v)
        print(f"    [{i}] 0x{ASUS_SC:03X} = {('0x%02X' % v) if v is not None else 'None'}"
              f"  (IBF={(v or 0) & IBF and 1}, OBF={(v or 0) & OBF and 1})")
        time.sleep(0.02)
    good = [v for v in vals if v is not None]
    if not good:
        print("  ✗ 读不到值")
        io.close()
        return 1
    if all(v == 0xFF for v in good):
        print("  ✗ 恒为 0xFF → 该端口在此硬件上无设备")
    else:
        print(f"  ✓ 可读: {[hex(v) for v in good]}")
    # 也读数据端口
    print(f"    0x{ASUS_DATA:03X} 直接读 = {['0x%02X' % (io.inb(ASUS_DATA) or 0) for _ in range(4)]}")

    # ---- L2: 标准读命令，与 ec_sys 交叉验证 ----
    print(f"\n[L2] 用标准 EC 读命令（0x80）经 0x{ASUS_DATA:03X}/0x{ASUS_SC:03X} 读 EC RAM")
    if ref is None:
        print(f"    读不到 {EC_RAM}（先 modprobe ec_sys write_support=1）")
    else:
        print(f"    参考: ec_sys 有 {len(ref)} 字节")

    addrs = [0x00, 0x01, 0x02, 0x03, 0x10, 0x11, 0x40, 0x41, 0x42, 0x50, 0x61, 0x70, 0x71, 0x72]
    match = 0
    got_any = False
    for a in addrs:
        v = ec.read_ram(a)
        if v is not None:
            got_any = True
        r = ref[a] if ref and a < len(ref) else None
        mark = ""
        if v is not None and r is not None:
            if v == r:
                mark = "  ✓ 一致"
                match += 1
            else:
                mark = f"  ✗ 不一致 (ec_sys=0x{r:02X})"
        print(f"    0x25C 读 EC[0x{a:02X}] = "
              f"{('0x%02X' % v) if v is not None else 'None'}{mark}")

    # ---- L2b: 对照 0x62/0x66（内核端口）----
    print(f"\n[L2b] 对照：同样的读命令走内核端口 0x{ACPI_DATA:02X}/0x{ACPI_SC:02X}")
    ec2 = EcPort(io, ACPI_DATA, ACPI_SC, "ACPI 0x62/0x66")
    for a in (0x00, 0x40, 0x70):
        v = ec2.read_ram(a)
        r = ref[a] if ref and a < len(ref) else None
        mark = ""
        if v is not None and r is not None and v == r:
            mark = "  ✓ 一致"
        print(f"    0x62 读 EC[0x{a:02X}] = {('0x%02X' % v) if v is not None else 'None'}{mark}")

    # ---- L3: 尝试 Windows 的写序列 ----
    if pwm is not None:
        print(f"\n[L3] 尝试 Windows 写序列（PWM={pwm}）—— 危险操作")
        print(f"    驱动序列: out 0x25D,0xff → out 0x25D,0x82 → out 0x25C,0x35 → in 0x25C")
        print(f"    另外需要先进入 fan test mode（钥匙），其命令未知")

        # 先复现只读部分：发 0xff 和 0x82，看响应
        for label, cmd, arg in (("out 0x25D,0xff", 0xFF, None),
                                ("out 0x25D,0x82", 0x82, None),
                                ("out 0x25D,0x82 + out 0x25C,0x35", 0x82, 0x35)):
            if not ec._wait(False):
                print(f"    {label}: EC 忙，跳过")
                continue
            io.outb(ASUS_SC, cmd)
            if arg is not None:
                if ec._wait(False):
                    io.outb(ASUS_DATA, arg)
            time.sleep(0.05)
            st = io.inb(ASUS_SC)
            d = io.inb(ASUS_DATA) if st is not None and (st & OBF) else None
            print(f"    {label}: 状态=0x{(st or 0):02X}"
                  f"  数据={('0x%02X' % d) if d is not None else '-'}")
        print("\n    ⚠ 只做了命令回显测试，未写 PWM 值。")
        print("      要真正写 PWM 需要先确认 test mode 使能命令（下一步工作）。")

    io.close()

    # ---- 结论 ----
    print("\n" + "=" * 76)
    print("结论")
    print("=" * 76)
    if match >= 3:
        print(f"""
  ★ 0x25C/0x25D 是可用的 EC 端口！{match}/{len(addrs)} 个地址与内核 ec_sys 一致。

  这意味着：Windows 的 AsusSAIO 驱动走的就是这条路，而我们能在 Linux 复现。

  下一步：
    1) 在 test mode 下（用端口直读，不受 Windows 那个"读阻塞"限制）
       定位 PWM 寄存器 / RPM 寄存器 / test mode 使能寄存器
    2) 复现完整写序列: out 0x25D,0x82 → out 0x25C,0x35 → out 0x25C,duty
""")
    elif got_any:
        print(f"""
  △ 0x25C/0x25D 能读出数据，但 {match}/{len(addrs)} 与 ec_sys 一致 —— 语义不同。

  可能：这对端口访问的是 EC 的另一块地址空间，或需要先发解锁命令。
""")
    else:
        print("""
  ✗ 0x25C/0x25D 读不到数据。

  说明该端口对在此硬件上不直接用于 EC RAM 访问，
  需要继续分析驱动的完整写序列（可能先要发特定解锁命令）。
""")
    return 0


if __name__ == "__main__":
    sys.exit(main())
