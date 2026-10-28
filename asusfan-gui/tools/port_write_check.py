#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
port_write_check.py — 验证写入是否真的到达 EC 端口

背景
    读通了（用 /dev/port 能读出 EC 固件版本 "3.13"），但写命令看不出任何效果，
    EC 状态位 (0x25C/0x25D) 也不变。
    怀疑：/dev/port 的"写"被内核过滤，或写入方向不对。

本脚本做三个对照
    A. /dev/port 方式：写一个探针值到 0x25C，再读回，看是否留下痕迹
    B. iopl(3) + 内联 out/in 指令：同样操作（直接执行端口指令，绕过 /dev/port）
    C. 对比两者结果，判断哪种写入方式真正到达硬件

安全
    * 探针值只用 0x00 / 0xFF 这类"中性"值，且只写 0x25C/0x25D（ASUS 私有端口）
    * 不发送任何具体命令序列（不碰 test mode / PWM）
    * 读回后打印状态，便于判断端口是否有反应

用法
    sudo python3 port_write_check.py
"""

from __future__ import annotations

import ctypes
import mmap
import os
import sys
import time

DEVPORT = "/dev/port"
ASUS_DATA = 0x25C
ASUS_SC = 0x25D

libc = ctypes.CDLL("libc.so.6", use_errno=True)


class DevPortIO:
    name = "/dev/port"

    def __init__(self):
        self.fd = os.open(DEVPORT, os.O_RDWR)

    def inb(self, port: int):
        try:
            os.lseek(self.fd, port, os.SEEK_SET)
            b = os.read(self.fd, 1)
            return b[0] if b else None
        except OSError as e:
            return f"ERR{e.errno}"

    def outb(self, port: int, val: int):
        try:
            os.lseek(self.fd, port, os.SEEK_SET)
            n = os.write(self.fd, bytes([val & 0xFF]))
            return n == 1
        except OSError as e:
            return f"ERR{e.errno}"

    def close(self):
        os.close(self.fd)


class IoplIO:
    name = "iopl(3)+in/out"
    _buf_in = None
    _buf_out = None

    def __init__(self):
        rc = libc.iopl(3)
        if rc != 0:
            self.ok = False
            return
        self.ok = True
        code_in = bytes([0x89, 0xF8, 0x89, 0xC2, 0xEC, 0x0F, 0xB6, 0xC0, 0xC3])
        code_out = bytes([0x89, 0xF8, 0x89, 0xC2, 0x89, 0xF0, 0xEE, 0xC3])
        # ★ 必须保留引用，否则 GC 后 segfault
        IoplIO._buf_in = mmap.mmap(-1, len(code_in),
                                   prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC)
        IoplIO._buf_in.write(code_in)
        IoplIO._buf_out = mmap.mmap(-1, len(code_out),
                                    prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC)
        IoplIO._buf_out.write(code_out)
        self._inb = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int)(
            ctypes.addressof(ctypes.c_char.from_buffer(IoplIO._buf_in)))
        self._outb = ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.c_int)(
            ctypes.addressof(ctypes.c_char.from_buffer(IoplIO._buf_out)))

    def inb(self, port: int):
        return self._inb(port)

    def outb(self, port: int, val: int):
        self._outb(port, val & 0xFF)
        return True

    def close(self):
        pass


def probe(io, tag: str):
    print(f"\n=== {tag} ===")
    print(f"  初始: 0x{ASUS_DATA:03X}={io.inb(ASUS_DATA)}  0x{ASUS_SC:03X}={io.inb(ASUS_SC)}")

    # 写-读对照：对 0x25C 写几个值，看读回是否变化
    for v in (0x00, 0x55, 0xAA, 0xFF):
        r = io.outb(ASUS_DATA, v)
        time.sleep(0.02)
        back = io.inb(ASUS_DATA)
        st = io.inb(ASUS_SC)
        print(f"  out 0x{ASUS_DATA:03X},{v:#04x} → 写{'成功' if r is True else r}"
              f"   读回 0x{ASUS_DATA:03X}={back}   0x{ASUS_SC:03X}={st}")

    # 对命令口做同样测试
    print(f"  -- 命令口 0x{ASUS_SC:03X} --")
    for v in (0x00, 0x55, 0xFF):
        r = io.outb(ASUS_SC, v)
        time.sleep(0.02)
        back = io.inb(ASUS_SC)
        print(f"  out 0x{ASUS_SC:03X},{v:#04x} → 写{'成功' if r is True else r}"
              f"   读回={back}")


def main() -> int:
    if os.geteuid() != 0:
        print("需要 root", file=sys.stderr)
        return 1

    print("=" * 74)
    print("验证写入是否真的到达 EC 端口（0x25C/0x25D）")
    print("=" * 74)

    # ---- A: /dev/port ----
    try:
        a = DevPortIO()
        probe(a, "A. /dev/port 方式")
        a.close()
    except OSError as e:
        print(f"\nA. /dev/port 打开失败: {e}")

    # ---- B: iopl ----
    try:
        b = IoplIO()
        if not b.ok:
            print("\nB. iopl(3) 不可用")
        else:
            probe(b, "B. iopl(3) + 内联 in/out 指令")
            b.close()
    except Exception as e:                      # noqa: BLE001
        print(f"\nB. iopl 方式异常: {e}")

    # ---- C: 恢复 ----
    print("\n=== C. 恢复端口到中性状态 ===")
    try:
        c = DevPortIO()
        c.outb(ASUS_SC, 0x00)
        time.sleep(0.05)
        c.outb(ASUS_DATA, 0x00)
        print(f"  已写 0x{ASUS_SC:03X}=0x00, 0x{ASUS_DATA:03X}=0x00")
        print(f"  读回: 0x{ASUS_DATA:03X}={c.inb(ASUS_DATA)}  0x{ASUS_SC:03X}={c.inb(ASUS_SC)}")
        c.close()
    except OSError as e:
        print(f"  恢复失败: {e}")

    print("\n" + "=" * 74)
    print("""
  判读：
    * 如果 A 和 B 的"读回"都等于写入值 → 端口就是普通寄存器（写入会保留）
    * 如果读回值始终不变（比如一直是 0x02/0x00）→ 说明端口由 EC 控制，
      写入被 EC 消化，读回反映的是 EC 的状态 —— 这是**正常**的
    * 如果 A 写入报错（ERR）而 B 正常 → /dev/port 写被内核限制，必须用 iopl
    * 如果 A、B 写入后读回都不变，且 EC 状态位也不变 →
      说明这对端口需要更完整的时序（可能要配合 0x25D 的特定握手）
""")
    return 0


if __name__ == "__main__":
    sys.exit(main())
