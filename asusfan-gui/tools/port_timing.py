#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
port_timing.py — 看清 0x25C/0x25D 的状态时序（决定正确的等待条件）

已观察到的现象（port_write_check.py）
    写 0x25D（命令口） → 读回 0x25D = 0x08   （bit3 置位）
    写 0x25C（数据口） → 读回 0x25D = 0x00   （bit3 清零）
    → bit3(0x08) 很可能是 EC 的"忙/就绪"标志

为什么要看时序
    我的写命令一直硬冲（不等状态），EC 大概没准备好接收，命令被丢弃。
    驱动里那个 sub_1734 等待函数就是在做这件事，但需要确定它等的是哪个位、
    以及位是"等到置 1"还是"等到清 0"。

本脚本
    只做**观察**，不发送任何风扇命令：
      1. 静默采样 0x25D / 0x25C（看基线）
      2. 写一次 0x25D=0x00，然后以 1ms 间隔连续采样 0x25D，记录它如何变化
      3. 写一次 0x25C=0x00，同样采样
      4. 重复 3 次，确认规律
    根据结果可以确定：写入前/后应该等哪个位、等多久。

用法
    sudo python3 port_timing.py
"""

from __future__ import annotations

import ctypes
import mmap
import os
import sys
import time

DEVPORT = "/dev/port"
DATA = 0x25C
STAT = 0x25D


class IO:
    """用 /dev/port（已验证读写都可用）。"""

    def __init__(self):
        self.fd = os.open(DEVPORT, os.O_RDWR)

    def inb(self, port: int):
        try:
            os.lseek(self.fd, port, os.SEEK_SET)
            b = os.read(self.fd, 1)
            return b[0] if b else None
        except OSError:
            return None

    def outb(self, port: int, val: int) -> bool:
        try:
            os.lseek(self.fd, port, os.SEEK_SET)
            os.write(self.fd, bytes([val & 0xFF]))
            return True
        except OSError:
            return False

    def close(self):
        os.close(self.fd)


def sample_seq(io: IO, ms: int = 30, step: float = 0.001):
    """连续采样 0x25D/0x25C，返回 [(t_ms, stat, data), ...]"""
    out = []
    t0 = time.monotonic()
    for _ in range(ms):
        out.append(((time.monotonic() - t0) * 1000, io.inb(STAT), io.inb(DATA)))
        time.sleep(step)
    return out


def run_case(io: IO, label: str, port: int, val: int):
    print(f"\n--- {label}: out 0x{port:03X}, {val:#04x} ---")
    before = (io.inb(STAT), io.inb(DATA))
    print(f"    写前: 0x{STAT:03X}={before[0]}  0x{DATA:03X}={before[1]}")
    io.outb(port, val)
    seq = sample_seq(io, ms=25, step=0.001)
    # 只打印值发生变化的采样点
    prev = None
    shown = 0
    for t, s, d in seq:
        cur = (s, d)
        if cur != prev:
            print(f"    t={t:6.1f}ms  0x25D={s if s is not None else '?'}"
                  f"  0x25C={d if d is not None else '?'}")
            prev = cur
            shown += 1
            if shown > 12:
                print("    …（后续稳定）")
                break
    final = seq[-1]
    print(f"    25ms 后: 0x25D={final[1]}  0x25C={final[2]}")


def main() -> int:
    if os.geteuid() != 0:
        print("需要 root", file=sys.stderr)
        return 1

    print("=" * 74)
    print("端口状态时序诊断（只观察，不发风扇命令）")
    print("=" * 74)

    io = IO()
    print(f"\n[0] 基线（静默 2 秒，每秒采样 5 次）")
    for i in range(10):
        print(f"    t={i*0.2:.1f}s  0x25D={io.inb(STAT)}  0x25C={io.inb(DATA)}")
        time.sleep(0.2)

    print("\n[1] 写命令口 0x25D，观察状态位的自动变化（关键）")
    for i in range(3):
        run_case(io, f"命令口 第{i+1}次", STAT, 0x00)
        time.sleep(0.1)

    print("\n[2] 写数据口 0x25C，观察状态位")
    for i in range(3):
        run_case(io, f"数据口 第{i+1}次", DATA, 0x00)
        time.sleep(0.1)

    print("\n[3] 模拟真实命令序列：out 0x25D=0xFF → 0x25D=0xDD → 0x25C=0x82/0x31/0x01")
    print("    （只发序列，不等待，观察状态位如何走）")
    io.outb(STAT, 0x00)
    time.sleep(0.1)
    steps = [("0x25D", STAT, 0xFF), ("0x25D", STAT, 0xDD),
             ("0x25C", DATA, 0x82), ("0x25C", DATA, 0x31), ("0x25C", DATA, 0x01)]
    for name, port, val in steps:
        io.outb(port, val)
        time.sleep(0.0005)
        print(f"    out {name},{val:#04x}  →  0x25D={io.inb(STAT)}  0x25C={io.inb(DATA)}")
        # 再采样 5ms 看是否自动变化
        seq = sample_seq(io, ms=6, step=0.001)
        vals = sorted({(s, d) for _, s, d in seq})
        if len(vals) > 1:
            print(f"        （5ms 内状态变化: {vals}）")

    print("\n[4] 收尾：把两个端口写回 0x00")
    io.outb(STAT, 0x00)
    time.sleep(0.05)
    io.outb(DATA, 0x00)
    print(f"    0x25D={io.inb(STAT)}  0x25C={io.inb(DATA)}")
    io.close()

    print("\n" + "=" * 74)
    print("""
  根据 [1]/[2] 的结果判断正确的等待条件：
    * 若写完 0x25D 后 bit3(0x08) 会自动在 N 毫秒内清零 →
      发送下一条命令前应轮询等待 bit3 == 0（我加进脚本即可）
    * 若 bit3 一直保持置位不变 → bit3 不是"忙"标志，
      那等待条件要看 bit0（OBF）或 bit1（IBF），与标准 EC 一致
    * 若写入后状态位完全不变 → 说明这对端口是"只写不改"的，
      写入确实被 EC 消化，需要靠外部反馈（温度/声音）判断效果
""")
    return 0


if __name__ == "__main__":
    sys.exit(main())
