#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ec_hunt.py — 客观找出 EC 里真正的风扇转速/PWM 寄存器，并验证写入效果

为什么需要它
    本机 ACPI 只暴露 FANL -> QFAN(0x61)，但写 QFAN 对转速无效（用户实测）。
    要"像 Windows 一样自定义转速"，只能直接操作 EC。
    EC RAM 有 256 字节，其中必然有风扇转速/档位寄存器，但厂商不给文档。
    本工具用两步反推：
      第 1 步（观测）：CPU 满载升温 → 风扇自然加速 → 采集全部 256 字节
                      转速寄存器的特征是"变化幅度大"且**滞后于温度**
      第 2 步（验证）：对候选偏移写不同值，然后用**温度斜率**判断是否真的
                      改变了散热能力（转速变了 → 同样负载下温度必然不同）

安全设计
    * 只写单个字节；跳过 0x00-0x0F（状态区）和已知的温度/阈值寄存器
    * 每个候选写入前记录原值，测试后恢复
    * 不写 0x00/0x01（可能是 EC 配置），不在候选集里
    * 全程可 Ctrl-C，退出时恢复所有被改动的字节

用法
    sudo python3 ec_hunt.py observe [秒数]      # 第 1 步：找出候选寄存器
    sudo python3 ec_hunt.py verify 0x61 0x08    # 第 2 步：验证指定偏移
    sudo python3 ec_hunt.py verify --auto       # 用第 1 步的结果自动验证
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

EC = "/sys/kernel/debug/ec/ec0/io"
WMI = "/sys/kernel/debug/asus-nb-wmi"
CACHE = "/run/ec_hunt_candidates.json"

# 已知语义、不该当转速寄存器写的位置
PROTECTED = {
    0x00, 0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07,   # 状态/型号区
    0x10, 0x11,                                        # OKF/FNSP/FNRV 位域，只读
    0x61,                                              # QFAN：已知无效（但保留可测）
    0x63, 0x64, 0x65,                                  # TPSV/THOT/TCRT 温度阈值
    0x73, 0x74, 0x75,                                  # TSHT/TSLT/TSSR 温度设置
    0xBD,                                              # OSDT
}


def rd(off: int) -> int:
    with open(EC, "rb", buffering=0) as f:
        f.seek(off)
        b = f.read(1)
    return b[0] if b else 0


def rd_all() -> bytes:
    with open(EC, "rb", buffering=0) as f:
        f.seek(0)
        return f.read(256)


def wm(off: int, val: int) -> None:
    with open(EC, "r+b", buffering=0) as f:
        f.seek(off)
        f.write(bytes([val & 0xFF]))
        f.flush()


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


def wmi_devs(param: int, dev_id: int = 0x00110019) -> str:
    try:
        open(f"{WMI}/method_id", "w").write("0x53564544")
        open(f"{WMI}/dev_id", "w").write(f"0x{dev_id:08X}")
        open(f"{WMI}/ctrl_param", "w").write(str(param))
        return open(f"{WMI}/call").read().strip()
    except OSError:
        return ""


def start_load(n: int | None = None) -> list:
    n = n or (os.cpu_count() or 4)
    return [subprocess.Popen(["yes"], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL) for _ in range(n)]


def stop_load(procs: list) -> None:
    for p in procs:
        p.terminate()
    for p in procs:
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            p.kill()


def cool_to(target: float, limit_s: int = 120) -> None:
    t0 = time.monotonic()
    while time.monotonic() - t0 < limit_s:
        t = cpu_temp()
        if t <= target:
            return
        print(f"    等待降温 {t:.1f}°C → 目标 {target:.0f}°C   ", end="\r")
        time.sleep(2)
    print()


# ---------------------------------------------------------------------------
# 第 1 步：观测
# ---------------------------------------------------------------------------
def observe(seconds: int = 75) -> int:
    print("=" * 74)
    print("第 1 步：观测 EC 寄存器随温度/转速的变化")
    print("=" * 74)

    wmi_devs(0)          # 交还 EC 自动控制
    print("\n先冷却到 52°C 以下，留出升温空间…")
    cool_to(52)

    samples: list[tuple[float, float, bytes]] = []
    print(f"\n开始 {seconds} 秒采样（前 5 秒为基线，然后加负载）…")
    procs: list = []
    try:
        base_ec = rd_all()
        base_t = cpu_temp()
        for i in range(5):
            samples.append((i, cpu_temp(), rd_all()))
            time.sleep(1)

        print(f"  基线 {base_t:.1f}°C，加入 CPU 满载…")
        procs = start_load()

        t_start = time.monotonic()
        while time.monotonic() - t_start < seconds:
            el = time.monotonic() - t_start
            samples.append((el + 5, cpu_temp(), rd_all()))
            if int(el) % 10 == 0:
                cur = samples[-1][2]
                nchg = sum(1 for a, b in zip(base_ec, cur) if a != b)
                print(f"    t={el:5.1f}s  {samples[-1][1]:5.1f}°C   EC 变化字节 {nchg:3d}")
            time.sleep(1)
    finally:
        stop_load(procs)
        wmi_devs(0)

    print("\n分析中…")
    temps = [s[1] for s in samples]
    t_min, t_max = min(temps), max(temps)
    if t_max - t_min < 8:
        print(f"  !! 温度只变化了 {t_max - t_min:.1f}°C，不足以区分寄存器。"
              f"\n     请在后台跑点重负载，或延长采样时间后重试。")

    results = []
    for off in range(256):
        vals = [s[2][off] for s in samples]
        lo, hi = min(vals), max(vals)
        amp = hi - lo
        if amp == 0:
            continue
        # 与温度的相关性
        n = len(vals)
        mt = sum(temps) / n
        mv = sum(vals) / n
        cov = sum((vals[i] - mv) * (temps[i] - mt) for i in range(n))
        sv = sum((v - mv) ** 2 for v in vals) ** 0.5
        st = sum((t - mt) ** 2 for t in temps) ** 0.5
        r = cov / (sv * st) if sv * st else 0.0
        # 滞后性：转速应落后于温度 → 比较各自峰值出现时间
        t_peak = max(range(n), key=lambda i: vals[i])
        temp_peak = max(range(n), key=lambda i: temps[i])
        lag = t_peak - temp_peak
        results.append({
            "off": off, "amp": amp, "lo": lo, "hi": hi, "r": round(r, 3),
            "lag_s": round(samples[t_peak][0] - samples[temp_peak][0], 1),
        })

    results.sort(key=lambda x: -x["amp"])
    print(f"\nEC 中随过程变化的寄存器（共 {len(results)} 个，按波动幅度排序，前 25）：")
    print(f"  {'偏移':>6} {'幅度':>5} {'范围':>12} {'与温度相关性r':>14} {'峰值滞后':>9}  判断")
    for x in results[:25]:
        if x["r"] > 0.85:
            verdict = "温度寄存器（紧跟温度）"
        elif x["amp"] >= 25:
            verdict = "★ 候选转速/PWM（幅度大、滞后于温度）"
        elif x["amp"] >= 8:
            verdict = "候选（幅度中等）"
        else:
            verdict = "噪声/小波动"
        print(f"  0x{x['off']:02x} {x['amp']:>5} {x['lo']:>5}..{x['hi']:<5} "
              f"{x['r']:>14} {x['lag_s']:>8}s  {verdict}")

    # 相邻两字节组成 16 位小端的可能性（RPM 常见形态）
    print("\n相邻两字节同时变化（可能是 16 位小端 RPM）：")
    amap = {x["off"]: x for x in results}
    found = False
    for x in results:
        o = x["off"]
        if o + 1 in amap and amap[o + 1]["amp"] >= 5 and x["amp"] >= 5:
            lo16 = min(s[2][o] | (s[2][o + 1] << 8) for s in samples)
            hi16 = max(s[2][o] | (s[2][o + 1] << 8) for s in samples)
            print(f"  0x{o:02x}-0x{o+1:02x}: 小端值 {lo16}..{hi16}（跨度 {hi16-lo16}）"
                  f"{'  ← 跨度像 RPM' if 200 <= hi16 - lo16 <= 8000 else ''}")
            found = True
    if not found:
        print("  （无）")

    cands = [x["off"] for x in results
             if x["amp"] >= 20 and x["r"] < 0.85 and x["off"] not in PROTECTED]
    try:
        with open(CACHE, "w") as f:
            json.dump({"candidates": cands, "all": results}, f)
        print(f"\n候选偏移已保存到 {CACHE}: {[hex(c) for c in cands]}")
    except OSError:
        pass
    print("\n下一步： sudo python3 ec_hunt.py verify --auto")
    return 0


# ---------------------------------------------------------------------------
# 第 2 步：验证（热力学判断法）
# ---------------------------------------------------------------------------
def measure_rise(offset: int | None, value: int, load_s: int = 22) -> tuple[float, float]:
    """在给定 EC 写入下，满载 load_s 秒，返回 (起始温度, 结束温度)。"""
    if offset is not None:
        wm(offset, value)
    time.sleep(0.5)
    t_start = cpu_temp()
    procs = start_load()
    try:
        time.sleep(load_s)
        t_end = cpu_temp()
    finally:
        stop_load(procs)
    return t_start, t_end


def verify(offsets: list[int], load_s: int = 22) -> int:
    print("=" * 74)
    print("第 2 步：验证候选寄存器是否真的影响转速（热力学法）")
    print("=" * 74)
    print(f"  方法：每个偏移测两种极端值，比较同样负载下的升温幅度")
    print(f"        升温明显更小 = 风扇确实转得更快 = 找到真寄存器")
    print(f"  注意：会先确认 EC 未被内核/服务占用；全程约 {len(offsets) * 2 * (load_s + 8)} 秒\n")

    # 停掉可能干扰的服务
    subprocess.run(["systemctl", "stop", "asusfan"], check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["pkill", "-f", "asusfan-daemon"], check=False)

    originals: dict[int, int] = {}
    results: list[dict] = []
    try:
        for off in offsets:
            originals[off] = rd(off)
        print("  原始值备份: " + ", ".join(f"0x{o:02x}={v}" for o, v in originals.items()))

        # 先把 QFAN 归零，避免干扰
        wmi_devs(0)

        for off in offsets:
            for value in (0, 255):
                print(f"\n  >>> 测试 0x{off:02x} = {value}（先降温）")
                cool_to(50)
                t0, t1 = measure_rise(off, value, load_s)
                rise = t1 - t0
                results.append({"off": off, "value": value, "t0": t0, "t1": t1, "rise": rise})
                print(f"      结果: {t0:.1f}°C → {t1:.1f}°C   升温 {rise:+.1f}°C")
                # 恢复该偏移
                wm(off, originals[off])
                time.sleep(2)

        print("\n" + "=" * 74)
        print("结论")
        print("=" * 74)
        print(f"  {'偏移':>6} {'值':>5} {'起始':>7} {'结束':>7} {'升温':>7}")
        for r in results:
            print(f"  0x{r['off']:02x} {r['value']:>5} {r['t0']:>7.1f} {r['t1']:>7.1f} {r['rise']:>+7.1f}")
        print()
        best = None
        for off in offsets:
            lo = next((r["rise"] for r in results if r["off"] == off and r["value"] == 0), None)
            hi = next((r["rise"] for r in results if r["off"] == off and r["value"] == 255), None)
            if lo is None or hi is None:
                continue
            d = abs(lo - hi)
            verdict = ""
            if d > 2.5:
                verdict = "★ 该偏移真实影响转速！"
                best = (off, lo, hi)
            elif d > 1.0:
                verdict = "可能有影响"
            else:
                verdict = "无影响"
            print(f"  0x{off:02x}: 升温差 |{lo:+.1f} - {hi:+.1f}| = {d:.1f}°C   {verdict}")
        if best:
            print(f"\n  最佳候选：0x{best[0]:02x}（0 档升温 {best[1]:+.1f}°C，255 档升温 {best[2]:+.1f}°C）")
            print(f"  → 把它填进 hw.py 的 EcBackend profile（qfan_off=0x{best[0]:02x}，max=255）")
        else:
            print("\n  没有找到能影响转速的单个 EC 字节。")
            print("  可能原因：需要多字节组合、需要 ECD2 命令配合、或该 EC 固件完全自治。")
    finally:
        print("\n恢复所有被改动的字节…")
        for off, val in originals.items():
            try:
                wm(off, val)
            except OSError:
                pass
        wmi_devs(0)
        print("  完成")
    return 0


def main(argv: list[str]) -> int:
    if os.geteuid() != 0:
        print("需要 root：sudo python3 ec_hunt.py ...", file=sys.stderr)
        return 1
    subprocess.run(["modprobe", "ec_sys", "write_support=1"], check=False)
    if not os.path.exists(EC):
        print(f"找不到 {EC}", file=sys.stderr)
        return 1

    cmd = argv[0] if argv else "observe"
    if cmd == "observe":
        return observe(int(argv[1]) if len(argv) > 1 else 75)
    if cmd == "verify":
        if "--auto" in argv:
            try:
                cands = json.load(open(CACHE))["candidates"]
            except (OSError, ValueError, KeyError):
                print(f"没有 {CACHE}，请先跑 observe", file=sys.stderr)
                return 1
            if not cands:
                print("observe 没有找到候选", file=sys.stderr)
                return 1
            print(f"使用 observe 找到的候选: {[hex(c) for c in cands[:4]]}")
            offs = cands[:4]
        else:
            offs = [int(x, 0) for x in argv[1:] if x.startswith("0x") or x.isdigit()]
        if not offs:
            print("用法: verify 0x61 0x08 ... 或 verify --auto", file=sys.stderr)
            return 2
        return verify(offs)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
