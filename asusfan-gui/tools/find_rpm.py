#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
find_rpm.py — 在 EC RAM 里找出"真实风扇转速"寄存器

思路（黑盒、不需要任何厂商文档）：
  1. 让 CPU 满载把温度顶上去，风扇会自然加速 → EC 里与转速相关的寄存器会显著变化
  2. 以固定间隔连续采样 EC RAM 全部 256 字节
  3. 找出随时间变化最剧烈、且变化范围符合"转速"特征的字节

判据：
  * 温度寄存器：变化幅度与 k10temp 同步，通常在 30..100（十进制摄氏度）
  * 转速寄存器：变化范围大（几十到几百），且**滞后于温度**（温度先升，转速后升）
  * 16 位转速：常见 0..8000 RPM，小端存储 → 相邻两字节同时变化且高字节小

用法： sudo python3 find_rpm.py [采样秒数，默认 60]
"""

from __future__ import annotations

import os
import subprocess
import sys
import time

EC = "/sys/kernel/debug/ec/ec0/io"
WMI = "/sys/kernel/debug/asus-nb-wmi"


def ec_read() -> bytes | None:
    try:
        with open(EC, "rb", buffering=0) as f:
            f.seek(0)
            return f.read(256)
    except OSError:
        return None


def cpu_temp() -> float | None:
    for i in range(12):
        p = f"/sys/class/hwmon/hwmon{i}/name"
        try:
            if open(p).read().strip() == "k10temp":
                return int(open(f"/sys/class/hwmon/hwmon{i}/temp1_input").read()) / 1000
        except OSError:
            continue
    return None


def set_fan(pct: int, dev_id: int = 0x00110019) -> str:
    try:
        open(f"{WMI}/method_id", "w").write("0x53564544")
        open(f"{WMI}/dev_id", "w").write(f"0x{dev_id:08X}")
        open(f"{WMI}/ctrl_param", "w").write(str(pct))
        return open(f"{WMI}/call").read().strip()
    except OSError:
        return ""


def main() -> int:
    if os.geteuid() != 0:
        print("需要 root", file=sys.stderr)
        return 1
    if not os.path.exists(EC):
        print(f"找不到 {EC}（modprobe ec_sys write_support=1）", file=sys.stderr)
        return 1

    seconds = int(sys.argv[1]) if len(sys.argv) > 1 else 60
    nproc = os.cpu_count() or 4

    print(f"采样 {seconds} 秒，{nproc} 线程满载让风扇自然加速…")
    print(f"{'t':>4} {'Tctl':>7} {'EC变化字节数':>12}  说明")
    print("-" * 72)

    samples: list[tuple[float, float, bytes]] = []
    procs = []
    try:
        # 先冷却一下，保证有足够变化空间
        set_fan(0)
        base = ec_read()
        t0 = cpu_temp() or 0
        while t0 > 52 and len(samples) < 120:
            print(f"   等待降温: {t0:.1f}°C", end="\r")
            time.sleep(2)
            t0 = cpu_temp() or 0
        print(" " * 40, end="\r")

        # 起负载
        for _ in range(nproc):
            procs.append(subprocess.Popen(["yes"], stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL))

        t_start = time.monotonic()
        for i in range(seconds):
            d = ec_read()
            t = cpu_temp()
            if d:
                samples.append((time.monotonic() - t_start, t or 0, d))
            if i % 5 == 0 and samples:
                base_d = samples[0][2]
                changed = sum(1 for a, b in zip(base_d, d) if a != b) if d else 0
                print(f"{i:>4} {t:>7.1f} {changed:>12}")
            time.sleep(1)
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()
        set_fan(0)
        print("\n已恢复 0 档")

    if len(samples) < 5:
        print("采样太少，无法分析")
        return 1

    first = samples[0][2]
    last = samples[-1][2]
    # 每个偏移的 min/max/波动幅度
    stats = []
    for off in range(256):
        vals = [s[2][off] for s in samples]
        lo, hi = min(vals), max(vals)
        stats.append((hi - lo, off, lo, hi, first[off], last[off]))

    stats.sort(reverse=True)
    print("\n变化最剧烈的 EC 偏移（波动幅度降序，前 20）：")
    print(f"  {'偏移':>5} {'幅度':>5} {'最小':>5} {'最大':>5} {'起始':>5} {'结束':>5}  推测")
    for amp, off, lo, hi, f0, f1 in stats[:20]:
        guess = ""
        if 20 <= lo and hi <= 110 and amp < 40:
            guess = "疑似温度（°C）"
        elif amp >= 60:
            guess = "疑似转速/PWM（大范围变化）"
        elif 0 <= lo and hi <= 255 and amp >= 20:
            guess = "疑似转速/PWM"
        print(f"  0x{off:02x} {amp:>5} {lo:>5} {hi:>5} {f0:>5} {f1:>5}  {guess}")

    # 相邻两字节同时大幅变化 → 可能是 16 位小端 RPM
    print("\n相邻两字节同时大幅变化的组合（可能的 16 位小端寄存器）：")
    found = False
    for amp, off, lo, hi, _, _ in stats[:60]:
        if off + 1 < 256:
            nxt = next((s for s in stats if s[1] == off + 1), None)
            if nxt and nxt[0] >= 20 and amp >= 20:
                low_end = max(s[2][off] for s in samples) | (max(s[2][off + 1] for s in samples) << 8)
                low_st = min(s[2][off] for s in samples) | (min(s[2][off + 1] for s in samples) << 8)
                print(f"  0x{off:02x}-0x{off+1:02x}: 幅度 {amp}/{nxt[0]}"
                      f"  小端值范围 {low_st}..{low_end}  (跨度 {low_end - low_st})")
                found = True
    if not found:
        print("  （无）")

    # 温度曲线对照
    print("\n温度与主要候选的相关性：")
    temps = [s[1] for s in samples]
    for amp, off, lo, hi, _, _ in stats[:8]:
        vals = [s[2][off] for s in samples]
        # 皮尔逊相关系数
        n = len(vals)
        mv, mt = sum(vals) / n, sum(temps) / n
        cov = sum((vals[i] - mv) * (temps[i] - mt) for i in range(n))
        sv = sum((v - mv) ** 2 for v in vals) ** 0.5
        st = sum((t - mt) ** 2 for t in temps) ** 0.5
        r = cov / (sv * st) if sv * st else 0
        print(f"  0x{off:02x}: 与 Tctl 相关系数 r = {r:+.3f}"
              f"  {'← 紧跟温度（可能是温度寄存器）' if r > 0.8 else ('← 与温度关系弱（可能是转速：滞后）' if r < 0.6 else '')}")

    print("\n结论提示：")
    print("  * 若某个偏移波动幅度大（>50）且与温度相关系数偏低 → 很可能就是风扇转速")
    print("  * 若相邻两字节的小端值跨度在 0..8000 之间 → 那是 RPM")
    print("  * 若全表都没有类似特征 → EC 不暴露转速，只能靠温度响应间接判断")
    return 0


if __name__ == "__main__":
    sys.exit(main())
