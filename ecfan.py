#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ecfan.py — 直接通过 EC（嵌入式控制器）读写华硕笔记本风扇

为什么需要它
  本机（Zenbook UM5302TA）的 BIOS 没有实现 ASUS WMI 的 DEVS/DSTS 方法，
  但 DSDT 里存在一条真实的 ACPI 风扇控制路径：

      Scope (_SB.ATKD) {
          Method (FANL, 1, Serialized) {
              ^^PCI0.SBRG.EC0.QFAN = Arg0            // EC RAM 偏移 0x61
              ^^PCI0.SBRG.EC0.ECD2 (0x72, 0xB4)      // 通知 EC 应用
              Return (Arg0)
          }
          Method (GQFS, 0) {                          // 读
              Local0 = 0x00030000
              Local1 = ^^PCI0.SBRG.EC0.QFAN
              Local1 &= 0x0F
              Local0 |= Local1
              Return (Local0)
          }
      }

  其中 ECD2 的展开是（EC_CMD/EC_SC=0x66, EC_DATA=0x62）：
      while (EC66 & 0x02) sleep(10ms);   EC66 = cmd;
      while (EC66 & 0x02) sleep(10ms);   EC62 = data;
      while (EC66 & 0x02) sleep(10ms);

本脚本就是逐字复刻这个序列，所以行为与 BIOS 自己的 FANL 一致（含 EC 忙等待）。

前置条件
  modprobe ec_sys write_support=1
  → EC RAM 出现在 /sys/kernel/debug/ec/ec0/io（256 字节）
  → 需要 root

用法
  python3 ecfan.py read                 # 读风扇当前值 / EC 状态
  python3 ecfan.py dump                 # 打印 EC RAM 全部 256 字节
  python3 ecfan.py write 4              # 写 QFAN=4 并触发 ECD2
  python3 ecfan.py watch 10             # 每秒打印一次风扇值，共 10 次
"""

from __future__ import annotations

import os
import sys
import time

EC_IO = "/sys/kernel/debug/ec/ec0/io"
QFAN = 0x61          # 风扇控制寄存器（低 4 位有效，见 GQFS 的 & 0x0F）
EC_DATA = 0x62       # ECD2 的数据口
EC_SC = 0x66         # ECD2 的状态/命令口，bit1 = IBF(忙)
EC_FLAG_IBF = 0x02
OSDT = 0xBD          # ECD2 生效的前置条件，应为 1
ECD2_CMD, ECD2_DATA = 0x72, 0xB4
TIMEOUT_S = 2.0
QFAN_MAX = 15        # 低 4 位


class Ec:
    def __init__(self, path: str = EC_IO):
        self.fd = open(path, "r+b", buffering=0)
        self.raw = open(path, "rb", buffering=0)

    def rm(self, off: int) -> int:
        self.raw.seek(off)
        b = self.raw.read(1)
        if not b:
            raise OSError(f"读取 EC 偏移 0x{off:02x} 失败")
        return b[0]

    def wm(self, off: int, val: int) -> None:
        self.fd.seek(off)
        self.fd.write(bytes([val & 0xFF]))
        self.fd.flush()

    def wait_idle(self, tag: str = "") -> bool:
        deadline = time.monotonic() + TIMEOUT_S
        while time.monotonic() < deadline:
            if not (self.rm(EC_SC) & EC_FLAG_IBF):
                return True
            time.sleep(0.01)
        print(f"  !! EC 忙等待超时（{tag}），EC66=0x{self.rm(EC_SC):02x}", file=sys.stderr)
        return False

    def ecd2(self, cmd: int, data: int) -> bool:
        """复刻 DSDT 的 ECD2(cmd, data)。"""
        if not self.wait_idle("pre"):
            return False
        self.wm(EC_SC, cmd)
        if not self.wait_idle("cmd"):
            return False
        self.wm(EC_DATA, data)
        if not self.wait_idle("data"):
            return False
        return True

    def read_fan(self) -> int:
        return self.rm(QFAN) & 0x0F

    def write_fan(self, value: int) -> int:
        """复刻 FANL：先写 QFAN，再 ECD2(0x72, 0xB4)。"""
        value = max(0, min(QFAN_MAX, int(value)))
        self.wm(QFAN, value)
        self.ecd2(ECD2_CMD, ECD2_DATA)
        return value

    def snapshot(self) -> dict:
        return {
            "qfan_raw": self.rm(QFAN),
            "fan": self.read_fan(),
            "ec62": self.rm(EC_DATA),
            "ec66": self.rm(EC_SC),
            "osdt": self.rm(OSDT),
            "temps_raw": {f"0x{o:02x}": self.rm(o) for o in range(0x70, 0x76)},
        }

    # -- 原始 8 位读写（用于判定全字节是否有意义）----------------------------
    def write_raw(self, value: int) -> int:
        value &= 0xFF
        self.wm(QFAN, value)
        self.ecd2(ECD2_CMD, ECD2_DATA)
        return value


def cpu_temp() -> float | None:
    """k10temp 的 Tctl（毫摄氏度）。"""
    try:
        with open("/sys/class/hwmon/hwmon4/temp1_input") as f:
            return int(f.read().strip()) / 1000.0
    except (OSError, ValueError):
        for hw in range(10):
            p = f"/sys/class/hwmon/hwmon{hw}/name"
            try:
                with open(p) as f:
                    if f.read().strip() == "k10temp":
                        with open(f"/sys/class/hwmon/hwmon{hw}/temp1_input") as g:
                            return int(g.read().strip()) / 1000.0
            except OSError:
                continue
    return None


def fmt(s: dict) -> str:
    t = " ".join(f"{k}={v}" for k, v in s["temps_raw"].items())
    return (f"风扇值={s['fan']}  QFAN原始=0x{s['qfan_raw']:02x}  "
            f"EC62=0x{s['ec62']:02x}  EC66=0x{s['ec66']:02x}  OSDT={s['osdt']}  [{t}]")


def main(argv: list[str]) -> int:
    if os.geteuid() != 0:
        print("需要 root：sudo python3 ecfan.py ...", file=sys.stderr)
        return 1
    if not os.path.exists(EC_IO):
        print(f"找不到 {EC_IO}\n先执行: modprobe ec_sys write_support=1\n"
              f"（若仍未出现，确认 /sys/kernel/debug 已挂载且内核有 CONFIG_ACPI_EC_DEBUGFS）",
              file=sys.stderr)
        return 1

    cmd = argv[0] if argv else "read"
    ec = Ec()

    if cmd == "read":
        print(fmt(ec.snapshot()))
        return 0

    if cmd == "dump":
        for base in range(0, 0x100, 16):
            row = " ".join(f"{ec.rm(base + i):02x}" for i in range(16))
            print(f"  {base:#04x}: {row}")
        return 0

    if cmd == "write":
        if len(argv) < 2:
            print("用法: python3 ecfan.py write <0..15>", file=sys.stderr)
            return 2
        val = int(argv[1], 0)
        before = ec.snapshot()
        print("写入前:", fmt(before))
        if before["osdt"] != 1:
            print("  !! OSDT != 1，ECD2 不会生效（BIOS/驱动初始化未完成？）", file=sys.stderr)
        got = ec.write_fan(val)
        time.sleep(0.5)
        after = ec.snapshot()
        print(f"写入 QFAN={got} 后:", fmt(after))
        if after["fan"] != got:
            print(f"  !! 回读不一致：期望 {got}，实际 {after['fan']}"
                  f"（可能被 EC/BIOS 覆盖为自动控制）", file=sys.stderr)
        return 0

    if cmd == "watch":
        n = int(argv[1]) if len(argv) > 1 else 10
        for i in range(n):
            print(f"  t={i:3}s  {fmt(ec.snapshot())}")
            if i < n - 1:
                time.sleep(1)
        return 0

    if cmd == "raw":
        # 读写整个 8 位 QFAN，用来判断"只有低 4 位有效"还是全字节都有效
        if len(argv) < 2:
            print(f"当前 QFAN 原始 = 0x{ec.rm(QFAN):02x}", file=sys.stderr)
            return 0
        val = int(argv[1], 0)
        print(f"写入 QFAN 原始 = 0x{val & 0xff:02x}")
        ec.write_raw(val)
        time.sleep(0.5)
        print(f"回读 QFAN 原始 = 0x{ec.rm(QFAN):02x}")
        return 0

    if cmd == "sweep":
        # 依次写若干 QFAN 值，记录 EC 回读与 CPU 温度，用耳朵+温度判断方向
        vals = [int(x, 0) for x in argv[1:]] or [0, 4, 8, 12, 15]
        hold = float(os.environ.get("HOLD", "6"))
        print(f"扫描 {vals}，每档保持 {hold:.0f}s（可用 HOLD=秒数 调整）")
        print(f"{'QFAN':>5} {'回读':>5} {'EC62':>5} {'Tctl':>7}  EC0x70-0x75")
        for v in vals:
            ec.write_fan(v)
            time.sleep(0.4)
            for i in range(int(hold)):
                s = ec.snapshot()
                t = cpu_temp()
                print(f"{v:>5} {s['fan']:>5} 0x{s['ec62']:02x} "
                      f"{(f'{t:.1f}' if t else '?'):>7}  "
                      f"{' '.join(str(x) for x in s['temps_raw'].values())}"
                      f"{'   <-- 刚写入' if i == 0 else ''}")
                time.sleep(1)
        return 0

    if cmd == "restore":
        ec.write_fan(0)
        time.sleep(0.5)
        print("已恢复 QFAN=0（自动控制）:", fmt(ec.snapshot()))
        return 0

    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
