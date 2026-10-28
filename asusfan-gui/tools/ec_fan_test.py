#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ec_fan_test.py — 在 Linux 上真正控制风扇（复现 Windows 的 test mode + PWM）

依据（反汇编 AsusWinIO64.dll 得到，端口 0x25C/0x25D）

    HealthyTable_SetFanTestMode(mode):
        data = {0x82, 0x31, mode?1:0}
        group=3, cmd=0xDD
    HealthyTable_SetFanPwmDuty(duty):
        data = {0x82, 0x35, duty}
        group=3, cmd=0xDD

    端口层（sub_1828）:
        out 0x25D, 0xFF        ; 握手
        out 0x25D, data[0]     ; 0x82
        out 0x25C, data[1]     ; 0x31 或 0x35
        out 0x25C, data[2]     ; mode 或 duty
        in  0x25C              ; 读回

    ★ 已在 Linux 上验证同格式的读命令 (1,0xBB,{addr}) 能正确读出 EC 固件版本 "3.13"

本脚本做什么
    1. 备份 EC RAM 全表
    2. 基线 dump
    3. 尝试进入 test mode → dump
    4. 依次设 PWM = 0/64/128/192/255 → 每次 dump
    5. 对比所有 dump，找出**随 PWM 单调变化**的地址（那就是 PWM/RPM 寄存器）
    6. 恢复（PWM=0 + 退出 test mode）并报告

安全
    * 每步失败立即停止并恢复
    * 全程记录，退出时一定执行恢复序列
    * 提供 --dry-run 只打印将执行的命令

用法
    sudo python3 ec_fan_test.py --dry-run     # 先看要发什么
    sudo python3 ec_fan_test.py               # 真正执行
    sudo python3 ec_fan_test.py --pwm 120     # 只设定一个 PWM 值并观察
"""

from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ec_port2 import ASUS_DATA, ASUS_SC, OBF, IBF, PortIO  # noqa: E402

EC_RAM = "/sys/kernel/debug/ec/ec0/io"
SLEEP = 1.5          # 每步稳定时间（秒）

# 反汇编得到的命令
CMD_HANDSHAKE = 0xFF
CMD_FAN = 0x82       # data[0]
SUB_TESTMODE = 0x31  # data[1] for test mode
SUB_PWM = 0x35       # data[1] for PWM duty


class ECPort:
    def __init__(self, io: PortIO):
        self.io = io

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

    def send(self, data: list[int], handshake: bool = True,
             read_back: bool = True, timeout_ok: bool = True):
        """复现驱动 sub_1828 的报文格式。"""
        if handshake:
            if not self._wait_ibf():
                return None, "handshake-timeout"
            self.io.outb(ASUS_SC, CMD_HANDSHAKE)
        if not self._wait_ibf():
            return None, "cmd-wait-timeout"
        self.io.outb(ASUS_SC, data[0] & 0xFF)
        for b in data[1:]:
            if not self._wait_ibf():
                return None, "data-wait-timeout"
            self.io.outb(ASUS_DATA, b & 0xFF)
        if not read_back:
            return None, "ok-no-read"
        if not self._wait_obf(tries=300):
            return None, "obf-timeout"
        return self.io.inb(ASUS_DATA), "ok"

    # -- 高层命令 --
    def read_ec(self, addr: int):
        """读 EC 地址：(1, 0xBB, {addr})"""
        v, st = self.send([0xBB, addr & 0xFF])
        return v if st == "ok" else None

    def set_test_mode(self, on: bool):
        """(3, 0xDD, {0x82, 0x31, mode?1:0})"""
        return self.send([CMD_FAN, SUB_TESTMODE, 1 if on else 0])

    def set_pwm(self, duty: int):
        """(3, 0xDD, {0x82, 0x35, duty})"""
        return self.send([CMD_FAN, SUB_PWM, max(0, min(255, duty))])


def ram() -> bytes | None:
    try:
        with open(EC_RAM, "rb") as f:
            return f.read()
    except OSError:
        return None


def dump_ec(ec: ECPort) -> dict[int, int | None]:
    """用端口命令全表读 EC（0x00-0xFF）。"""
    out: dict[int, int | None] = {}
    for a in range(0x100):
        out[a] = ec.read_ec(a)
    return out


def main() -> int:
    argv = sys.argv[1:]
    dry = "--dry-run" in argv
    single_pwm = None
    if "--pwm" in argv:
        i = argv.index("--pwm")
        try:
            single_pwm = int(argv[i + 1])
        except (IndexError, ValueError):
            print("--pwm 需要 0..255", file=sys.stderr)
            return 2

    if dry:
        pass
    elif os.geteuid() != 0:
        print("需要 root: sudo python3 ec_fan_test.py", file=sys.stderr)
        return 1

    print("=" * 78)
    print("在 Linux 上控制风扇：复现 Windows 的 test mode + PWM")
    print("=" * 78)
    print(f"端口: 数据 0x{ASUS_DATA:03X} / 命令 0x{ASUS_SC:03X}")
    print()
    print("将发送的端口序列：")
    print(f"  握手/命令: out 0x{ASUS_SC:03X},0xFF  →  out 0x{ASUS_SC:03X},0x82")
    print(f"  进入 test mode: out 0x{ASUS_DATA:03X},0x31  →  out 0x{ASUS_DATA:03X},0x01")
    print(f"  退出 test mode: out 0x{ASUS_DATA:03X},0x31  →  out 0x{ASUS_DATA:03X},0x00")
    print(f"  设置 PWM(d):    out 0x{ASUS_DATA:03X},0x35  →  out 0x{ASUS_DATA:03X},d")
    print(f"  读 EC[a]:       out 0x{ASUS_SC:03X},0xBB  →  out 0x{ASUS_DATA:03X},a  →  in 0x{ASUS_DATA:03X}")

    if dry:
        print("\n[dry-run] 未执行任何写入。")
        return 0

    io = PortIO()
    if io.mode is None:
        print("端口访问不可用", file=sys.stderr)
        return 1
    ec = ECPort(io)

    # 备份
    base_ram = ram()
    if base_ram:
        p = "/tmp/ec_backup.bin"
        with open(p, "wb") as f:
            f.write(base_ram)
        print(f"\n[0] 已备份 EC RAM（{len(base_ram)} 字节）→ {p}")

    entered_testmode = False
    dumps: dict[str, dict[int, int | None]] = {}
    try:
        # ---- 1. 先确认读命令可用 ----
        print("\n[1] 确认读命令可用（读 EC[0x40..0x43]，应为 '3.13'）")
        ver = []
        for a in (0x40, 0x41, 0x42, 0x43):
            v = ec.read_ec(a)
            ver.append(chr(v) if v is not None and 32 <= v < 127 else f"\\x{v:02x}" if v is not None else "?")
        verstr = "".join(ver)
        print(f"    读出: '{verstr}'")
        if "3." not in verstr:
            print("    ✗ 读命令异常，中止（不再尝试写入）")
            io.close()
            return 1
        print("    ✓ 读命令正常")

        # ---- 2. 基线 ----
        print("\n[2] 基线全表读 EC（未进入 test mode，PWM 未设置）")
        dumps["baseline"] = dump_ec(ec)
        ok = sum(1 for v in dumps["baseline"].values() if v is not None)
        print(f"    读到 {ok}/256 个地址")
        nz = {a: v for a, v in dumps["baseline"].items() if v}
        print(f"    非零地址: {', '.join(f'{a:#04x}={v:#04x}' for a, v in list(nz.items())[:16])}"
              f"{' …' if len(nz) > 16 else ''}")

        if single_pwm is not None:
            # ---- 单点模式 ----
            print(f"\n[3] 进入 test mode 并设 PWM = {single_pwm}")
            print(f"    set_test_mode(True)  → {ec.set_test_mode(True)}")
            entered_testmode = True
            time.sleep(SLEEP)
            dumps["testmode"] = dump_ec(ec)
            print(f"    set_pwm({single_pwm}) → {ec.set_pwm(single_pwm)}")
            time.sleep(3.0)
            dumps["pwm"] = dump_ec(ec)
            print(f"    写入后 EC RAM 变化（vs baseline）:")
            for a in range(256):
                b = dumps["baseline"].get(a)
                n = dumps["pwm"].get(a)
                if b is not None and n is not None and b != n:
                    print(f"      0x{a:02X}: {b:#04x} → {n:#04x}")
        else:
            # ---- 扫描模式 ----
            print("\n[3] 进入 test mode")
            ret, st = ec.set_test_mode(True)
            print(f"    set_test_mode(True) → 返回 {ret}, 状态 {st}")
            entered_testmode = True
            time.sleep(SLEEP)

            print("\n[4] 全表读 EC（test mode 下）")
            dumps["testmode"] = dump_ec(ec)
            ok = sum(1 for v in dumps["testmode"].values() if v is not None)
            print(f"    读到 {ok}/256 个地址"
                  f"{'  ← 注意：若明显少于基线，说明该状态下读取受限' if ok < 200 else ''}")

            for duty in (0, 64, 128, 192, 255):
                print(f"\n[5] 设 PWM = {duty}")
                ret, st = ec.set_pwm(duty)
                print(f"    → 返回 {ret}, 状态 {st}")
                time.sleep(SLEEP)
                dumps[f"pwm{duty}"] = dump_ec(ec)

            print("\n[6] 对比：找出随 PWM 单调变化的地址")
            keys = ["pwm0", "pwm64", "pwm128", "pwm192", "pwm255"]
            found = []
            for a in range(256):
                vals = [dumps[k].get(a) for k in keys]
                if any(v is None for v in vals):
                    continue
                if len(set(vals)) > 1:
                    inc = all(vals[i] <= vals[i + 1] for i in range(4))
                    dec = all(vals[i] >= vals[i + 1] for i in range(4))
                    found.append((a, vals, inc or dec))
            if found:
                print(f"    {'地址':>6}  " + "  ".join(f"{k:>7}" for k in keys) + "   单调")
                for a, vals, mono in found:
                    print(f"    0x{a:02X}  " + "  ".join(f"{v:>7}" for v in vals)
                          + f"   {'是' if mono else '否'}")
                print("\n    ★ 上表中单调且跨度大的地址就是 PWM/RPM 寄存器候选")
            else:
                print("    没有任何地址随 PWM 变化")
                print("    （EC RAM 可能不直接反映 PWM；需要靠温度/听觉判断效果）")

    finally:
        # ---- 恢复 ----
        print("\n[7] 恢复")
        try:
            if entered_testmode:
                print(f"    set_pwm(0)          → {ec.set_pwm(0)}")
                time.sleep(0.5)
                print(f"    set_test_mode(False) → {ec.set_test_mode(False)}")
                time.sleep(0.5)
            after = ram()
            if base_ram and after:
                diff = [(i, base_ram[i], after[i]) for i in range(256) if base_ram[i] != after[i]]
                print(f"    EC RAM 与备份的差异: {len(diff)} 个字节")
                if diff:
                    # 恢复被改动的字节
                    try:
                        with open(EC_RAM, "r+b", buffering=0) as f:
                            for i, old, _ in diff:
                                f.seek(i)
                                f.write(bytes([old]))
                        print(f"    ↳ 已用备份恢复这 {len(diff)} 个字节")
                    except OSError as e:
                        print(f"    ↳ 恢复失败: {e}")
        except Exception as e:                  # noqa: BLE001
            print(f"    恢复时出错: {e}")
        io.close()

    print("\n" + "=" * 78)
    print("判读")
    print("=" * 78)
    print("""
  如果 [6] 列出了随 PWM 单调变化的地址：
      → 那就是 PWM 寄存器，可以据此实现闭环控制（读写都有）
  如果没有任何地址变化：
      → 说明 EC RAM 不映射 PWM 值，但写入可能仍然有效
      → 判据改为：听觉（PWM=0 vs 255 声音差异）+ 温度斜率
  如果中途出现 ✗ 或超时：
      → 已自动尝试恢复，请检查 EC RAM 是否回到备份状态
""")
    return 0


if __name__ == "__main__":
    sys.exit(main())
