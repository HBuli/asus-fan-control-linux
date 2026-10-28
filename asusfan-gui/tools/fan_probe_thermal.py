#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fan_probe_thermal.py — 用"功耗策略"逼风扇转起来，抓取真正的转速寄存器

为什么需要这个
    实测发现本机 CPU 满载时被压在 ~2 GHz（上限 4.77 GHz），温度停在 50°C，
    风扇根本不启动 —— 所以之前所有 EC 扫描都找不到转速寄存器（它没变化）。
    根因是 BIOS 功耗策略（platform_profile=balanced + throttle_thermal_policy=0）。

本脚本做什么
    1. 记录原始 platform_profile / throttle_thermal_policy
    2. 切到 performance 策略 → CPU 可以跑更高频率 → 温度上升 → 风扇启动
    3. 交替切换策略并采样 EC 全部 256 字节，找出：
         * 紧跟温度变化的（温度寄存器）
         * 与温度脱钩、随策略/转速独立变化的（转速/PWM 寄存器）
    4. 无论成功失败，退出时恢复原始策略

用法
    sudo python3 fan_probe_thermal.py [--seconds 90]
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

EC = "/sys/kernel/debug/ec/ec0/io"
WMI = "/sys/kernel/debug/asus-nb-wmi"
PP = "/sys/devices/platform/asus-nb-wmi/platform-profile/platform-profile-0/profile"
TTP = "/sys/devices/platform/asus-nb-wmi/throttle_thermal_policy"

KNOWN = {
    0x07: "EC温度区", 0x08: "EC温度区", 0x09: "EC温度区", 0x0A: "EC温度区", 0x0D: "EC温度区",
    0x10: "风扇状态位域(FNSP/FNRV/OKFx)",
    0x61: "QFAN(Quiet FAN)",
    0x63: "TPSV", 0x64: "THOT", 0x65: "TCRT",
    0x70: "EC温度1", 0x71: "EC温度2", 0x72: "EC温度3",
    0x73: "TSHT", 0x74: "TSLT", 0x75: "TSSR", 0xBD: "OSDT",
}


def rd(path: str) -> str:
    try:
        return open(path).read().strip()
    except OSError as e:
        return f"(err {e.errno})"


def wr(path: str, val: str) -> bool:
    try:
        open(path, "w").write(val)
        return True
    except OSError as e:
        print(f"    写入 {path} = {val} 失败: {e}")
        return False


def ec_all() -> bytes | None:
    try:
        with open(EC, "rb", buffering=0) as f:
            f.seek(0)
            return f.read(256)
    except OSError:
        return None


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


def all_freqs() -> list[int]:
    out = []
    for i in range(16):
        try:
            out.append(int(open(f"/sys/devices/system/cpu/cpu{i}/cpufreq/scaling_cur_freq").read()) // 1000)
        except OSError:
            pass
    return out


def start_load(n: int | None = None) -> list:
    """用 openssl 做纯计算负载（实测能占满 100% CPU）。"""
    n = n or (os.cpu_count() or 8)
    return [subprocess.Popen(["openssl", "speed", "-evp", "aes-256-cbc", "-seconds", "600"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for _ in range(n)]


def stop_load(ps: list) -> None:
    for p in ps:
        p.terminate()
    for p in ps:
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            p.kill()


def wmi_devs(param: int) -> None:
    try:
        open(f"{WMI}/method_id", "w").write("0x53564544")
        open(f"{WMI}/dev_id", "w").write("0x00110019")
        open(f"{WMI}/ctrl_param", "w").write(str(param))
        open(f"{WMI}/call").read()
    except OSError:
        pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=int, default=90)
    ap.add_argument("--no-restore", action="store_true", help="不恢复原策略（不推荐）")
    args = ap.parse_args()

    if os.geteuid() != 0:
        print("需要 root", file=sys.stderr)
        return 1
    subprocess.run(["modprobe", "ec_sys", "write_support=1"], check=False)
    if not os.path.exists(EC):
        print(f"找不到 {EC}（需要 ec_sys write_support=1）", file=sys.stderr)
        return 1

    orig_pp = rd(PP)
    orig_ttp = rd(TTP)
    print("=" * 76)
    print("用功耗策略逼风扇转起来，抓取转速寄存器")
    print("=" * 76)
    print(f"  原始 platform_profile = {orig_pp}")
    print(f"  原始 throttle_thermal = {orig_ttp}")
    print(f"  可选 profile: {rd(PP.rsplit('/',1)[0] + '/choices')}")

    samples: list[tuple[float, float, str, bytes, list[int]]] = []
    load: list = []
    try:
        wmi_devs(0)   # 交还 EC 自动控制

        print(f"\n  基线测量（10 秒，balanced）…")
        load = start_load()
        for i in range(10):
            time.sleep(1)
            d = ec_all()
            if d:
                samples.append((i, cpu_temp(), "balanced", d, all_freqs()))
        t = cpu_temp()
        fr = all_freqs()
        print(f"    balanced 满载: {t:.1f}°C  平均频率 {sum(fr)//max(1,len(fr))} MHz")

        print(f"\n  切换 platform_profile → performance，继续加热 {args.seconds} 秒…")
        if not wr(PP, "performance"):
            print("    !! 切换失败，尝试 throttle_thermal_policy=1")
            wr(TTP, "1")
        print(f"    现在 profile = {rd(PP)}  throttle = {rd(TTP)}")

        t_start = time.monotonic()
        last = 0
        while time.monotonic() - t_start < args.seconds:
            el = time.monotonic() - t_start
            d = ec_all()
            if d:
                samples.append((10 + el, cpu_temp(), "performance", d, all_freqs()))
            if el - last >= 8:
                last = el
                fr = all_freqs()
                print(f"    t={el:5.1f}s  {cpu_temp():5.1f}°C  平均频率 {sum(fr)//max(1,len(fr)):4d} MHz"
                      f"  EC[0x61]={d[0x61] if d else 0}  EC[0x10]={d[0x10] if d else 0}")
            time.sleep(1)
    finally:
        stop_load(load)
        if not args.no_restore:
            print(f"\n  恢复策略: platform_profile={orig_pp}, throttle={orig_ttp}")
            wr(PP, orig_pp)
            wr(TTP, orig_ttp)
            print(f"    现在 profile = {rd(PP)}  throttle = {rd(TTP)}")
        wmi_devs(0)

    if len(samples) < 15:
        print("采样不足")
        return 1

    temps = [s[1] for s in samples]
    freqs = [sum(s[4]) / max(1, len(s[4])) for s in samples]
    modes = [s[2] for s in samples]
    n = len(samples)
    print("\n" + "=" * 76)
    print(f"分析：温度 {min(temps):.1f} → {max(temps):.1f}°C（升幅 {max(temps)-min(temps):.1f}°C）")
    print(f"      频率 {int(min(freqs))} → {int(max(freqs))} MHz")
    print("=" * 76)

    rows = []
    for off in range(256):
        vals = [s[3][off] for s in samples]
        lo, hi = min(vals), max(vals)
        if hi == lo:
            continue
        mt = sum(temps) / n
        mv = sum(vals) / n
        cov = sum((vals[i] - mv) * (temps[i] - mt) for i in range(n))
        sv = sum((v - mv) ** 2 for v in vals) ** 0.5
        st = sum((t - mt) ** 2 for t in temps) ** 0.5
        r = cov / (sv * st) if sv * st else 0.0
        # 与"模式"(baseline/performance)的关系：取两段均值
        base_v = [s[3][off] for s in samples if s[2] == "balanced"]
        perf_v = [s[3][off] for s in samples if s[2] == "performance"]
        shift = (sum(perf_v) / len(perf_v) - sum(base_v) / len(base_v)) if base_v and perf_v else 0
        rows.append({"off": off, "amp": hi - lo, "lo": lo, "hi": hi,
                     "r": round(r, 3), "shift": round(shift, 1)})
    rows.sort(key=lambda x: -x["amp"])

    print(f"  {'偏移':>6} {'幅度':>5} {'范围':>12} {'r(Tctl)':>8} {'模式位移':>9}  判断")
    for x in rows[:30]:
        note = KNOWN.get(x["off"], "")
        if x["r"] > 0.9:
            verdict = "温度寄存器（紧跟 Tctl）"
        elif x["amp"] >= 12:
            verdict = "★ 候选：变化大（可能是转速/PWM）"
        elif x["amp"] >= 5:
            verdict = "候选（中等）"
        else:
            verdict = "小波动"
        tag = f"  [{note}]" if note else ""
        print(f"  0x{x['off']:02x} {x['amp']:>5} {x['lo']:>5}..{x['hi']:<5} "
              f"{x['r']:>8} {x['shift']:>9}  {verdict}{tag}")

    print("\n  相邻两字节联动（16 位小端 = RPM 常见形态）：")
    amap = {x["off"]: x for x in rows}
    hit = False
    for x in rows:
        o = x["off"]
        y = amap.get(o + 1)
        if y and x["amp"] >= 4 and y["amp"] >= 4:
            lo16 = min(s[3][o] | (s[3][o + 1] << 8) for s in samples)
            hi16 = max(s[3][o] | (s[3][o + 1] << 8) for s in samples)
            span = hi16 - lo16
            print(f"    0x{o:02x}-0x{o+1:02x}: 小端 {lo16}..{hi16}（跨度 {span}）"
                  f"{'  ← 跨度像 RPM！' if 200 <= span <= 9000 else ''}")
            hit = True
    if not hit:
        print("    （无）")

    print("\n  结论提示：")
    if max(temps) - min(temps) < 8:
        print("    * 温度升幅仍不足 8°C，说明 performance 策略也没放开功耗，")
        print("      或该机型散热很强。可以试 throttle_thermal_policy=1/2 再跑一次。")
    else:
        print("    * 温度已明显上升，上表中标注 ★ 的偏移就是下一步要写值验证的目标。")
        print("    * 用热力学法验证: sudo python3 ec_hunt.py verify <偏移>")
    return 0


if __name__ == "__main__":
    sys.exit(main())
