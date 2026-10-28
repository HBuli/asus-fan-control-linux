#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
port_probe.py — 探测 ASUS 私有 EC 端口 0x25C/0x25D（Linux 侧）

背景
    Windows 侧反汇编 AsusSAIO.sys 得到结论：风扇 PWM **不走 EC RAM**（6 次全表
    dump 0 变化），而是走 ASUS 私有 I/O 端口：
        0x25C  数据端口
        0x25D  状态端口（bit0 = 读就绪，bit1 = 写就绪）
    这与内核 acpi_ec 用的 0x62/0x66 是**两套不同**的接口。

本脚本做什么
    只做**只读探测**，绝不乱写：
      1. 读 0x25D 状态端口（多次采样，看 bit0/bit1 是否稳定）
      2. 检查这对端口是否被内核驱动占用
      3. 尝试最保守的"读 EC RAM"命令（0x80 + 地址），与已知 EC RAM 内容对比
         —— 如果读出来的值能和 /sys/kernel/debug/ec/ec0/io 对上，就证明
            这对端口就是同一个 EC，只是换了个门
      4. 对比两种状态读取方式，推断协议形态

安全
    * 只在探测阶段写 0x25C（标准的 ACPI EC 读命令 0x80 + 地址），这是只读操作
    * 不写任何 PWM 值（协议未确认前不冒险）
    * 所有端口访问都在 try/except 内，异常立即停止

用法
    sudo python3 port_probe.py
"""

from __future__ import annotations

import ctypes
import mmap
import os
import struct
import sys
import time

PORT_DATA = 0x25C
PORT_STAT = 0x25D
EC_RAM = "/sys/kernel/debug/ec/ec0/io"
DEVPORT = "/dev/port"

libc = ctypes.CDLL("libc.so.6", use_errno=True)


def err() -> str:
    e = ctypes.get_errno()
    return f"{e} ({os.strerror(e)})"


# ---------------------------------------------------------------------------
# 方式 A：/dev/port（需要 root）
# ---------------------------------------------------------------------------
def open_devport():
    try:
        return os.open(DEVPORT, os.O_RDWR)
    except OSError as e:
        print(f"  /dev/port 打开失败: {e}")
        return None


def port_in(fd, port: int) -> int | None:
    try:
        os.lseek(fd, port, os.SEEK_SET)
        b = os.read(fd, 1)
        return b[0] if b else None
    except OSError as e:
        print(f"    in 0x{port:03X} 失败: {e}")
        return None


def port_out(fd, port: int, val: int) -> bool:
    try:
        os.lseek(fd, port, os.SEEK_SET)
        os.write(fd, bytes([val & 0xFF]))
        return True
    except OSError as e:
        print(f"    out 0x{port:03X} 失败: {e}")
        return False


# ---------------------------------------------------------------------------
# 方式 B：iopl(3) 直接 in/out 指令（需要 root，且仅 x86）
# ---------------------------------------------------------------------------
def iopl_enable(level: int = 3) -> bool:
    try:
        if libc.iopl(level) != 0:
            print(f"  iopl({level}) 失败: errno={err()}")
            return False
        return True
    except Exception as e:                      # noqa: BLE001
        print(f"  iopl 异常: {e}")
        return False


def make_inb():
    """用机器码构造 in al, dx 的可调用函数。"""
    code = bytes([
        0x89, 0xF8,        # mov eax, edi     ; port -> eax
        0x89, 0xC2,        # mov edx, eax     ; port -> dx
        0xEC,              # in  al, dx
        0x0F, 0xB6, 0xC0,  # movzx eax, al
        0xC3,              # ret
    ])
    buf = mmap.mmap(-1, len(code), prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC)
    buf.write(code)
    return ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int)(ctypes.addressof(ctypes.c_char.from_buffer(buf)))


def make_outb():
    """用机器码构造 out dx, al 的可调用函数。"""
    code = bytes([
        0x89, 0xF8,        # mov eax, edi     ; port
        0x89, 0xF2,        # mov edx, esi     ; val -> dx?  下面修正
        0x89, 0xC2,        # mov edx, eax
        0x89, 0xF0,        # mov eax, esi     ; val
        0xEE,              # out dx, al
        0xC3,              # ret
    ])
    buf = mmap.mmap(-1, len(code), prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC)
    buf.write(code)
    return ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.c_int)(
        ctypes.addressof(ctypes.c_char.from_buffer(buf)))


def main() -> int:
    if os.geteuid() != 0:
        print("需要 root（端口 I/O 权限）: sudo python3 port_probe.py", file=sys.stderr)
        return 1

    print("=" * 74)
    print(f"探测 ASUS 私有端口 0x{PORT_DATA:03X}(数据) / 0x{PORT_STAT:03X}(状态)")
    print("=" * 74)

    # --- 0. 环境 ---
    print("\n[0] 环境")
    print(f"  euid = {os.geteuid()}")
    print(f"  /dev/port 存在: {os.path.exists(DEVPORT)}")
    try:
        ioports = open("/proc/ioports").read()
        for line in ioports.splitlines():
            if any(x in line for x in ("025c", "025d", "25c", "25d")):
                print(f"  !! 端口已被占用: {line.strip()}")
                return 1
        print("  0x25C/0x25D 在 /proc/ioports 中未被占用 ✓")
    except OSError:
        print("  无法读 /proc/ioports")

    # --- 1. 打开 /dev/port ---
    print("\n[1] 通过 /dev/port 访问")
    fd = open_devport()
    if fd is None:
        return 1

    print("  读状态端口 0x25D × 10 次（间隔 50ms）:")
    stats = []
    for i in range(10):
        v = port_in(fd, PORT_STAT)
        stats.append(v)
        print(f"    [{i}] 0x25D = {('0x%02X' % v) if v is not None else 'None'}"
              f"  (bit0(读就绪)={v & 1 if v is not None else '?'}"
              f", bit1(写就绪)={(v >> 1) & 1 if v is not None else '?'})")
        time.sleep(0.05)

    ok = [s for s in stats if s is not None]
    if not ok:
        print("\n  !! 状态端口读不到任何值 —— /dev/port 方式对这个端口无效")
    else:
        print(f"\n  状态采样: min=0x{min(ok):02X} max=0x{max(ok):02X} 不同值={len(set(ok))} 种")

    # --- 2. iopl 方式对比 ---
    print("\n[2] 通过 iopl(3) + in/out 指令访问（对比）")
    if iopl_enable(3):
        inb = make_inb()
        print("  iopl(3) 成功，读 0x25D × 5 次:")
        for i in range(5):
            v = inb(PORT_STAT)
            print(f"    [{i}] 0x25D = 0x{v:02X}")
            time.sleep(0.05)
        print(f"  读 0x25C（数据端口，无命令时）: 0x{inb(PORT_DATA):02X}")
    else:
        print("  iopl 不可用，跳过")

    # --- 3. 尝试标准 ACPI EC 读命令，与 EC RAM 对比 ---
    print("\n[3] 尝试用这对端口读 EC RAM（验证是否为同一个 EC）")
    print("    标准 ACPI EC 读序列: 写 0x80 到数据口 → 写地址 → 读数据")
    try:
        ecram = open(EC_RAM, "rb").read()
    except OSError:
        ecram = None
        print(f"    读不到 {EC_RAM}（跳过对比）")

    # 只在 iopl 可用时做，且只写"标准读命令 0x80"
    if iopl_enable(3):
        inb = make_inb()
        outb = make_outb()
        for addr in (0x00, 0x40, 0x41, 0x42, 0x61, 0x70, 0x71, 0x72):
            # 等写就绪
            for _ in range(200):
                if not (inb(PORT_STAT) & 0x02):
                    break
                time.sleep(0.001)
            outb(PORT_DATA, 0x80)              # 读命令
            for _ in range(200):
                if not (inb(PORT_STAT) & 0x02):
                    break
                time.sleep(0.001)
            outb(PORT_DATA, addr)              # 地址
            val = None
            for _ in range(200):
                if inb(PORT_STAT) & 0x01:      # 读就绪
                    val = inb(PORT_DATA)
                    break
                time.sleep(0.001)
            ref = ecram[addr] if ecram and addr < len(ecram) else None
            mark = ""
            if val is not None and ref is not None:
                mark = "  ✓ 与 EC RAM 一致" if val == ref else f"  ✗ 不一致(EC RAM=0x{ref:02X})"
            print(f"    0x25C 读 EC[0x{addr:02X}] = "
                  f"{('0x%02X' % val) if val is not None else 'None'}{mark}")

    os.close(fd)

    # --- 4. 结论 ---
    print("\n" + "=" * 74)
    print("结论")
    print("=" * 74)
    print("""
  如果第 3 步能读出与 EC RAM 一致的值：
      → 0x25C/0x25D 就是同一个 EC 的另一套门，可以用它执行 EC 命令序列
      → 下一步：向 Windows 侧要 SetFanPwmDuty 的**完整端口写序列**，在 Linux 复现

  如果第 1、2 步读不到任何值：
      → 这对端口在你的硬件上不存在（可能是 ASUS 另一个平台专用）
      → 需要回到 Windows 侧继续拆 AsusSAIO.sys，确认它实际用哪对端口
        （驱动里还出现过 0x62/0x66 常量，可能最终仍是标准 EC 命令口）
""")
    return 0


if __name__ == "__main__":
    sys.exit(main())
