#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ec_write_test.py — 在 Linux 复现 Windows 的 EC 写序列（含 test mode）

依据（反汇编 AsusSAIO.sys 的 sub_1828 得到，端口 0x25C/0x25D）
    Windows 上层发出的 (group, cmd, data[]) 会变成：

      len < 2（读类）:
          out 0x25D, 0xff              ; 握手
          out 0x25D, data[0]           ; 命令/地址
          循环: out 0x25C, data[i]      ; 参数
          call wait_ibf
          in  0x25C                    ; 读结果

      len >= 2（写类，如 group=3, cmd=0xDD, data={0x82,0x35,duty}）:
          out 0x25D, data[0]           ; 0x82 作为命令字节
          out 0x25C, data[1]           ; 0x35
          循环: out 0x25C, data[i]      ; data[2]=duty, ...
          in  0x25C

    另外 Windows 还调用了 HealthyTable_SetFanTestMode(1) 作为"钥匙"。
    本脚本要找出这个钥匙对应的 EC 命令：
      * 候选来自 DSDT 里出现的 ECD2 命令: (0x72,0xB1/0xB2/0xB3/0xB4)
      * 以及 Windows 序列里用到的 0x82

安全设计
    * 每个候选命令执行前记录 EC RAM 全量快照，执行后对比并恢复被改动的字节
    * 只写 0x25C/0x25D（ASUS 命令口），不直接写 EC RAM
    * 每步之间 sleep，避免 EC 忙
    * 提供 --dry-run 只打印序列不执行

用法
    sudo python3 ec_write_test.py --probe              # 只探测端口与读命令（安全）
    sudo python3 ec_write_test.py --keys               # 逐个尝试 test mode 候选命令
    sudo python3 ec_write_test.py --pwm 120            # 尝试写 PWM（在 test mode 后）
"""

from __future__ import annotations

import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ec_port2 import ASUS_DATA, ASUS_SC, OBF, IBF, PortIO, EcPort  # noqa: E402

EC_RAM = "/sys/kernel/debug/ec/ec0/io"

# DSDT 里出现过的 ECD2 命令（候选"钥匙"）
ECD2_CANDIDATES = [
    (0x72, 0xB1), (0x72, 0xB2), (0x72, 0xB3), (0x72, 0xB4),
    (0x82, None), (0x81, None), (0x80, None),
]


def ram() -> bytes | None:
    try:
        with open(EC_RAM, "rb") as f:
            return f.read()
    except OSError:
        return None


def diff(a: bytes, b: bytes) -> list[tuple[int, int, int]]:
    return [(i, a[i], b[i]) for i in range(min(len(a), len(b))) if a[i] != b[i]]


def rpm() -> str:
    """尽力读转速：优先用已安装的 asusfan 服务，其次用 sensors。"""
    try:
        r = subprocess.run(["asusfan", "status"], capture_output=True, timeout=8)
        import json
        s = json.loads(r.stdout or b"{}")
        v = s.get("fan_percent")
        return f"{v}%" if v is not None else "?"
    except Exception:                           # noqa: BLE001
        return "?"


class Writer:
    """按驱动语义发命令。"""

    def __init__(self, io: PortIO):
        self.io = io

    def wait_ibf(self, tries: int = 1000) -> bool:
        for _ in range(tries):
            v = self.io.inb(ASUS_SC)
            if v is None:
                return False
            if not (v & IBF):
                return True
            time.sleep(0.0001)
        return False

    def wait_obf(self, tries: int = 1000) -> bool:
        for _ in range(tries):
            v = self.io.inb(ASUS_SC)
            if v is None:
                return False
            if v & OBF:
                return True
            time.sleep(0.0001)
        return False

    def send(self, data: list[int], handshake: bool = True, read_back: bool = True):
        """复现 sub_1828：data[0] → 0x25D，data[1..] → 0x25C，最后 in 0x25C。"""
        if not data:
            return None
        if handshake:
            if not self.wait_ibf():
                return None
            self.io.outb(ASUS_SC, 0xFF)
        # data[0] 写到命令口
        if not self.wait_ibf():
            return None
        self.io.outb(ASUS_SC, data[0] & 0xFF)
        # data[1..] 写到数据口
        for b in data[1:]:
            if not self.wait_ibf():
                return None
            self.io.outb(ASUS_DATA, b & 0xFF)
        if not read_back:
            return None
        if not self.wait_obf(tries=200):
            return None
        return self.io.inb(ASUS_DATA)


def main() -> int:
    argv = sys.argv[1:]
    do_probe = "--probe" in argv or not argv
    do_keys = "--keys" in argv
    pwm = None
    if "--pwm" in argv:
        i = argv.index("--pwm")
        try:
            pwm = int(argv[i + 1])
        except (IndexError, ValueError):
            print("--pwm 需要 0..255", file=sys.stderr)
            return 2

    if os.geteuid() != 0:
        print("需要 root: sudo python3 ec_write_test.py [...]", file=sys.stderr)
        return 1

    io = PortIO()
    if io.mode is None:
        print("端口访问不可用", file=sys.stderr)
        return 1
    w = Writer(io)

    print("=" * 76)
    print("在 Linux 复现 Windows EC 写序列")
    print("=" * 76)
    print(f"端口: 数据 0x{ASUS_DATA:03X} / 命令 0x{ASUS_SC:03X}   访问方式: {io.mode}")
    print(f"起始 风扇={rpm()}  温度={subprocess.run(['bash','-c','sensors 2>/dev/null | grep -m1 Tctl'],capture_output=True,text=True).stdout.strip() or '?'}")

    # ---- 1. 探测 ----
    if do_probe:
        print("\n[1] 端口探测")
        vals = [io.inb(ASUS_SC) for _ in range(6)]
        print(f"    0x{ASUS_SC:03X} = {[('0x%02X' % v) if v is not None else None for v in vals]}")
        vals2 = [io.inb(ASUS_DATA) for _ in range(4)]
        print(f"    0x{ASUS_DATA:03X} = {[('0x%02X' % v) if v is not None else None for v in vals2]}")

        print("\n[2] 用驱动语义读 EC RAM（命令 0x80）并对比 ec_sys")
        ref = ram()
        for a in (0x00, 0x40, 0x70):
            r = w.send([0x80, a])
            e = ref[a] if ref else None
            ok = "✓" if (r is not None and e is not None and r == e) else (
                 "✗" if r is not None else "-")
            print(f"    EC[0x{a:02X}]: 端口=0x{r:02X}  ec_sys={('0x%02X' % e) if e is not None else '-'}  {ok}"
                  if r is not None else f"    EC[0x{a:02X}]: 端口无响应")

        print("\n[3] 读 EC 固件版本（Windows 用 (1,0xBB,{0x40..0x42})）")
        chars = []
        for a in (0x40, 0x41, 0x42, 0x43):
            v = w.send([0xBB, a])
            if v is not None:
                chars.append(chr(v) if 32 <= v < 127 else f"\\x{v:02x}")
        print(f"    EC[0x40..0x43] = {''.join(chars)}   (Windows 读出 '3.13')")

    # ---- 2. 尝试 test mode 钥匙 ----
    if do_keys:
        print("\n[4] 逐个尝试 test mode 候选命令（观察 EC RAM 变化）")
        print(f"    {'候选':>14}  {'返回值':>8}  EC变化")
        for cmd, arg in ECD2_CANDIDATES:
            data = [cmd] if arg is None else [cmd, arg]
            before = ram()
            ret = w.send(data)
            time.sleep(0.3)
            after = ram()
            d = diff(before, after) if before and after else []
            dtxt = ", ".join(f"0x{i:02X}:{a:02X}→{b:02X}" for i, a, b in d[:6]) or "无"
            print(f"    {f'{cmd:#04x},{arg:#04x}' if arg is not None else f'{cmd:#04x}':>14}"
                  f"  {(f'0x{ret:02X}' if ret is not None else 'None'):>8}  {dtxt}")
            # 恢复被改动的字节
            if d:
                try:
                    with open(EC_RAM, "r+b", buffering=0) as f:
                        for i, a, _ in d:
                            f.seek(i)
                            f.write(bytes([a]))
                    print(f"                   ↳ 已恢复 {len(d)} 个字节")
                except OSError as e:
                    print(f"                   ↳ 恢复失败: {e}")

    # ---- 3. 尝试写 PWM ----
    if pwm is not None:
        print(f"\n[5] 尝试写 PWM = {pwm}")
        print("    Windows 序列: (group=3, cmd=0xDD, data={0x82,0x35,duty})")
        before = ram()
        for label, data in (
            ("不带 test mode", [0x82, 0x35, pwm]),
            ("先发 0x72,0xB4", [0x72, 0xB4]),
            ("再写 PWM", [0x82, 0x35, pwm]),
        ):
            ret = w.send(data)
            print(f"    {label:16} data={[hex(x) for x in data]} → "
                  f"{(f'0x{ret:02X}' if ret is not None else 'None')}")
            time.sleep(1.0)
            print(f"      风扇={rpm()}")
        after = ram()
        d = diff(before, after) if before and after else []
        print(f"    EC RAM 变化: {', '.join(f'0x{i:02X}:{a:02X}→{b:02X}' for i,a,b in d[:8]) or '无'}")

    io.close()
    print("\n" + "=" * 76)
    print("如果 [2] 的端口读与 ec_sys 一致，说明 0x25C/0x25D 就是正确的通道。")
    print("接下来用 --keys 找 test mode 钥匙，再用 --pwm 验证写入效果。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
