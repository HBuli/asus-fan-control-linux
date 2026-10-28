#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ec_hunt2.py — 反推真正的风扇转速寄存器（修正版）

上一版的教训
    * `yes > /dev/null` 是 write 系统调用密集型，不是计算密集型：
      只把 Tctl 顶到 50°C，而风扇在 50°C 以下根本不转 → 找不到转速寄存器
    * 实测本机 EC 自报温度（0x70/0x71/0x72 = 37/38/43）比 k10temp 低，
      说明 EC 判断风扇启停用的是自己的温度阈值
    * 采样 1 秒太稀，EC 部分寄存器更新更慢，容易漏

本版改进
    1. 纯计算负载（多进程 × 浮点流水线），把温度真正顶到 75°C 以上
    2. 升温阶段自适应：一直加到"温度平台期"（说明风扇已经开始对抗）
    3. 采样间隔 0.5 秒，记录完整时间序列
    4. 判据改为：**在温度平台期仍持续单向变化的寄存器** = 转速寄存器
       （温度稳定但转速还在爬升，这是风扇加速的典型特征）

用法
    sudo python3 ec_hunt2.py            # 完整流程（约 4 分钟）
    sudo python3 ec_hunt2.py --target 80
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import sys
import time

EC = "/sys/kernel/debug/ec/ec0/io"
WMI = "/sys/kernel/debug/asus-nb-wmi"
CACHE = "/run/ec_hunt2.json"

# 语义已知、不作为转速候选
KNOWN = {
    0x00: "状态", 0x01: "状态", 0x02: "状态", 0x03: "状态", 0x04: "状态",
    0x05: "状态", 0x06: "状态", 0x07: "温度区", 0x08: "温度区", 0x09: "温度区",
    0x0A: "温度区", 0x0D: "温度区", 0x10: "风扇状态位域(FNSP/FNRV/OKFx)",
    0x61: "QFAN(Quiet FAN，已验证对转速无效)",
    0x63: "TPSV", 0x64: "THOT", 0x65: "TCRT",
    0x70: "EC温度1", 0x71: "EC温度2", 0x72: "EC温度3",
    0x73: "TSHT", 0x74: "TSLT", 0x75: "TSSR",
    0xBD: "OSDT",
}


def _burn(stop_flag) -> None:
    """纯计算负载：浮点流水线，避免 write 系统调用。"""
    x = 1.23456789
    while not stop_flag.is_set():
        for _ in range(20000):
            x = x * 1.0000001 + 0.0000001
            x = x ** 1.0000001 if x > 1e6 else x
        x = 1.23456789


def start_burn(n: int | None = None):
    """注意：Python 3.14 的 multiprocessing 默认是 forkserver，会重新导入主模块
    导致递归启动。这里显式用 fork 上下文。"""
    n = n or (os.cpu_count() or 4)
    ctx = mp.get_context("fork")
    stop_flag = ctx.Event()
    procs = [ctx.Process(target=_burn, args=(stop_flag,), daemon=True) for _ in range(n)]
    for p in procs:
        p.start()
    return stop_flag, procs


def stop_burn(stop_flag, procs) -> None:
    stop_flag.set()
    for p in procs:
        p.join(timeout=3)
        if p.is_alive():
            p.terminate()


def ec_all() -> bytes:
    with open(EC, "rb", buffering=0) as f:
        f.seek(0)
        return f.read(256)


def cpu_temp() -> float:
    for i in range(12):
        try:
            with open(f"/sys/class/hwmon/hwmon{i}/name") as f:
                if f.read().strip() == "k10temp":
                    with open(f"/sys/class/hwmon/hwmon{i}/temp1_input") as g:
                        return int(g.read().strip()) / 1000
        except OSError:
            continue
    return 0.0


def wmi_devs(param: int) -> str:
    try:
        open(f"{WMI}/method_id", "w").write("0x53564544")
        open(f"{WMI}/dev_id", "w").write("0x00110019")
        open(f"{WMI}/ctrl_param", "w").write(str(param))
        return open(f"{WMI}/call").read().strip()
    except OSError:
        return ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", type=float, default=78.0, help="升温目标温度")
    ap.add_argument("--max-seconds", type=int, default=240, help="最长升温时间")
    ap.add_argument("--cooldown", type=float, default=48.0, help="起始温度上限")
    args = ap.parse_args()

    if os.geteuid() != 0:
        print("需要 root", file=sys.stderr)
        return 1
    import subprocess
    subprocess.run(["modprobe", "ec_sys", "write_support=1"], check=False)
    if not os.path.exists(EC):
        print(f"找不到 {EC}", file=sys.stderr)
        return 1

    print("=" * 76)
    print(f"反推风扇转速寄存器（目标 {args.target:.0f}°C）")
    print("=" * 76)
    print("  原理：让风扇真正转起来（高温触发），观察哪些 EC 寄存器跟着变化。")
    print("        温度寄存器会紧跟 Tctl；转速寄存器会在温度平台期继续单向变化。\n")

    # 交还自动控制，避免干扰
    wmi_devs(0)

    print(f"  先降温到 {args.cooldown:.0f}°C 以下…")
    t0 = time.monotonic()
    while cpu_temp() > args.cooldown and time.monotonic() - t0 < 180:
        print(f"    {cpu_temp():.1f}°C   ", end="\r")
        time.sleep(2)
    print(" " * 30, end="\r")

    samples: list[tuple[float, float, bytes]] = []
    print(f"  开始采样 + 纯计算负载（{os.cpu_count()} 进程）…")
    print(f"  {'时间':>6} {'Tctl':>7} {'EC温度(70/71/72)':>18} {'EC变化字节':>10}")
    print("  " + "-" * 62)

    stop_flag, procs = start_burn()
    base = ec_all()
    t_start = time.monotonic()
    last_log = 0.0
    plateau_start = None
    try:
        while True:
            el = time.monotonic() - t_start
            if el > args.max_seconds:
                print("  （达到最长升温时间）")
                break
            t = cpu_temp()
            d = ec_all()
            samples.append((el, t, d))
            if el - last_log >= 5:
                last_log = el
                nchg = sum(1 for a, b in zip(base, d) if a != b)
                print(f"  {el:6.1f}s {t:7.1f} "
                      f"{f'{d[0x70]:3d}/{d[0x71]:3d}/{d[0x72]:3d}':>18} {nchg:>10}")
                # 平台期检测：最近 15 秒温度变化 < 0.8°C 且温度足够高
                if len(samples) > 30 and t >= 65:
                    recent = [s[1] for s in samples[-30:]]
                    if max(recent) - min(recent) < 0.8:
                        if plateau_start is None:
                            plateau_start = el
                            print(f"  → 检测到温度平台期（{t:.1f}°C），继续观察转速爬升…")
                        elif el - plateau_start > 25:
                            print("  → 平台期已足够长，结束采样")
                            break
            if t >= args.target:
                print(f"  → 已达目标温度 {t:.1f}°C")
                # 到了目标也再采 15 秒，看转速是否还在变
                for _ in range(30):
                    time.sleep(0.5)
                    samples.append((time.monotonic() - t_start, cpu_temp(), ec_all()))
                break
            time.sleep(0.5)
    finally:
        stop_burn(stop_flag, procs)
        wmi_devs(0)
        print("  负载已停止")

    if len(samples) < 20:
        print("采样太少")
        return 1

    temps = [s[1] for s in samples]
    print(f"\n  采样 {len(samples)} 点，温度 {min(temps):.1f} → {max(temps):.1f}°C"
          f"（升幅 {max(temps)-min(temps):.1f}°C）")
    if max(temps) - min(temps) < 10:
        print("  !! 升幅不足，结果不可靠。建议 --max-seconds 更大，或先关掉其它占用 CPU 的程序")

    # 分析
    print("\n" + "=" * 76)
    print("分析：哪些寄存器跟着变化")
    print("=" * 76)
    rows = []
    n = len(samples)
    for off in range(256):
        vals = [s[2][off] for s in samples]
        lo, hi = min(vals), max(vals)
        if hi == lo:
            continue
        # 与温度的相关性
        mt = sum(temps) / n
        mv = sum(vals) / n
        cov = sum((vals[i] - mv) * (temps[i] - mt) for i in range(n))
        sv = sum((v - mv) ** 2 for v in vals) ** 0.5
        st = sum((t - mt) ** 2 for t in temps) ** 0.5
        r = cov / (sv * st) if sv * st else 0.0
        # 单向性：序列中单调增加/减少的比例（转速爬升的特征）
        inc = sum(1 for i in range(1, n) if vals[i] > vals[i - 1])
        dec = sum(1 for i in range(1, n) if vals[i] < vals[i - 1])
        mono = max(inc, dec) / max(1, inc + dec)
        rows.append({"off": off, "amp": hi - lo, "lo": lo, "hi": hi,
                     "r": round(r, 3), "mono": round(mono, 2)})
    rows.sort(key=lambda x: -x["amp"])

    print(f"  {'偏移':>6} {'幅度':>5} {'范围':>12} {'r(Tctl)':>8} {'单向度':>7}  判断")
    for x in rows[:30]:
        note = KNOWN.get(x["off"], "")
        if x["r"] > 0.9 and x["amp"] < 40:
            verdict = "温度寄存器"
        elif x["amp"] >= 15 and x["mono"] >= 0.6:
            verdict = "★ 候选：变化大且单向（像转速爬升）"
        elif x["amp"] >= 8:
            verdict = "候选（幅度中等）"
        else:
            verdict = "小幅波动"
        tag = f"  [{note}]" if note else ""
        print(f"  0x{x['off']:02x} {x['amp']:>5} {x['lo']:>5}..{x['hi']:<5} "
              f"{x['r']:>8} {x['mono']:>7}  {verdict}{tag}")

    print("\n  相邻两字节联动（16 位小端，RPM 常见形态）：")
    amap = {x["off"]: x for x in rows}
    hit = False
    for x in rows:
        o = x["off"]
        y = amap.get(o + 1)
        if y and x["amp"] >= 5 and y["amp"] >= 5:
            lo16 = min(s[2][o] | (s[2][o + 1] << 8) for s in samples)
            hi16 = max(s[2][o] | (s[2][o + 1] << 8) for s in samples)
            span = hi16 - lo16
            mark = "  ← 跨度像 RPM！" if 200 <= span <= 9000 else ""
            print(f"    0x{o:02x}-0x{o+1:02x}: 小端 {lo16}..{hi16}（跨度 {span}）{mark}")
            hit = True
    if not hit:
        print("    （无）")

    cands = [x["off"] for x in rows
             if x["amp"] >= 8 and x["mono"] >= 0.55 and x["off"] not in KNOWN]
    try:
        with open(CACHE, "w") as f:
            json.dump({"candidates": cands, "rows": rows}, f)
        print(f"\n  候选已存 {CACHE}: {[hex(c) for c in cands[:8]]}")
    except OSError:
        pass

    print("\n  下一步：用热力学法验证候选")
    if cands:
        print(f"    sudo python3 {sys.argv[0]} --verify " + " ".join(hex(c) for c in cands[:4]))
    else:
        print("    没有找到明显候选。可能该 EC 的转速寄存器不通过 EC RAM 暴露"
              "（而是走 EC 命令接口 0x66/0x62），需要换思路。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
