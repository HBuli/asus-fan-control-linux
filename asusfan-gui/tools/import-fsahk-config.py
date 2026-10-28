#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
import-fsahk-config.py — 把 Windows 侧 FS.ahk 的 config.ini 整份搬到 Linux

    python3 import-fsahk-config.py                    # 自动找 Windows config.ini
    python3 import-fsahk-config.py --ini /path/to/config.ini
    python3 import-fsahk-config.py --dry-run          # 只显示将要写入的设置
    python3 import-fsahk-config.py --print            # 显示当前 Linux 侧设置

映射关系（两侧键名当初就是照 FS.ahk 对齐的）
    [General]                              →  Linux config
      AutoMode        = 1                  →  auto_mode
      CheckInterval   = 2000               →  check_interval
      TempTolerance   = 3                  →  tolerance
      ManualSpeed     = 45                 →  manual_speed
      SmartQuiet      = 1                  →  smart_quiet
      QuietFactor     = 0.60               →  quiet_factor
      FastFactor      = 0.85               →  fast_factor
      FastDuration    = 60                 →  fast_duration
      RiseThreshold   = 3                  →  rise_threshold
      RiseWindow      = 1000               →  rise_window
      SymEnabled      = 1                  →  sym_enabled
      SymCount        = 12                 →  sym_count
      SafeGuardEnabled= 1                  →  safe_enabled
      SafeGuardHigh   = 70                 →  safe_high
      SafeGuardLow    = 60                 →  safe_low
      SafeGuardSpeed  = 70                 →  safe_speed
    [Curve] Count/LowN/HighN/SpeedN        →  curve = [[low,high,speed], ...]

注意：Windows 的曲线可能有区间空隙（High1=35 而 Low2=40），
      Linux 侧会把它规整成连续区间（0–40），这是两边唯一的语义差异。
"""

from __future__ import annotations

import argparse
import configparser
import glob
import json
import os
import socket
import sys

DEFAULT_SOCK = "/run/asusfan.sock"

# 候选位置（Windows 分区挂载点）
CANDIDATES = [
    "/mnt/win*/AsusFanControl/config.ini",
    "/mnt/win*/华硕风扇*/config.ini",
    "/mnt/win*/*/config.ini",
]


def find_ini() -> str | None:
    for pat in CANDIDATES:
        hits = sorted(glob.glob(pat))
        for h in hits:
            if os.path.isfile(h):
                return h
    return None


def rpc(sock: str, req: dict, timeout: float = 60) -> dict:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(sock)
            s.sendall((json.dumps(req) + "\n").encode())
            data = b""
            while not data.endswith(b"\n"):
                chunk = s.recv(1 << 20)
                if not chunk:
                    break
                data += chunk
        return json.loads(data.decode() or "{}")
    except OSError as e:
        return {"ok": False, "why": f"无法连接 {sock}: {e}"}


def read_windows_ini(path: str) -> dict:
    """读 Windows 的 config.ini（可能是 UTF-16LE）并转成 Linux 配置字典。"""
    cp = None
    for enc in ("utf-16", "utf-8-sig", "utf-8", "gbk"):
        try:
            tmp = configparser.ConfigParser()
            tmp.optionxform = str          # ★ 保留键名大小写（FS.ahk 用 AutoMode）
            if tmp.read(path, encoding=enc):
                cp = tmp
                break
        except (UnicodeError, configparser.Error):
            continue
    if cp is None or not cp.sections():
        raise RuntimeError(f"无法解析 {path}")

    g = cp["General"] if cp.has_section("General") else cp[cp.sections()[0]]

    def _find(sec, key):
        """大小写不敏感地找键。"""
        lk = key.lower()
        for k in sec.keys():
            if k.lower() == lk:
                return k
        return None

    def gi(key, default=None):
        k = _find(g, key)
        if k is None:
            return default
        try:
            return g.getint(k)
        except (ValueError, TypeError):
            return default

    def gf(key, default=None):
        k = _find(g, key)
        if k is None:
            return default
        try:
            return g.getfloat(k)
        except (ValueError, TypeError):
            return default

    cfg: dict = {}
    m = {
        "auto_mode": gi("AutoMode"),
        "check_interval": gi("CheckInterval"),
        "tolerance": gi("TempTolerance"),
        "manual_speed": gi("ManualSpeed"),
        "smart_quiet": gi("SmartQuiet"),
        "quiet_factor": gf("QuietFactor"),
        "fast_factor": gf("FastFactor"),
        "fast_duration": gi("FastDuration"),
        "rise_threshold": gf("RiseThreshold"),
        "rise_window": gi("RiseWindow"),
        "sym_enabled": gi("SymEnabled"),
        "sym_count": gi("SymCount"),
        "safe_enabled": gi("SafeGuardEnabled"),
        "safe_high": gi("SafeGuardHigh"),
        "safe_low": gi("SafeGuardLow"),
        "safe_speed": gi("SafeGuardSpeed"),
    }
    for k, v in m.items():
        if v is None:
            continue
        if k in ("auto_mode", "smart_quiet", "sym_enabled", "safe_enabled"):
            cfg[k] = bool(v)
        elif k == "rise_threshold":
            cfg[k] = float(v)
        else:
            cfg[k] = v

    # ---- 曲线 ----
    csec = None
    for name in cp.sections():
        if name.lower() == "curve":
            csec = cp[name]
            break
    if csec is not None:
        ck = _find(csec, "Count")
        cnt = csec.getint(ck) if ck else 0
        curve = []
        for i in range(1, cnt + 1):
            kl = _find(csec, f"Low{i}")
            if kl is None:
                break
            lo = csec.getfloat(kl)
            kh = _find(csec, f"High{i}")
            hi = csec.getfloat(kh) if kh else 999.0
            ks = _find(csec, f"Speed{i}")
            sp = csec.getint(ks) if ks else 50
            curve.append([lo, hi, sp])
        if curve:
            cfg["curve"] = curve
    return cfg


def show(label: str, cfg: dict) -> None:
    print(f"\n{label}")
    order = ["auto_mode", "check_interval", "tolerance", "manual_speed",
             "smart_quiet", "quiet_factor", "fast_factor", "fast_duration",
             "rise_threshold", "rise_window", "sym_enabled", "sym_count",
             "safe_enabled", "safe_high", "safe_low", "safe_speed"]
    for k in order:
        if k in cfg:
            print(f"    {k:16} = {cfg[k]}")
    cv = cfg.get("curve") or []
    if cv:
        print(f"    {'curve':16} = {len(cv)} 档")
        for lo, hi, sp in cv:
            hs = "留空" if hi is None or float(hi) >= 999 else f"{float(hi):g}"
            print(f"        {float(lo):>5g} – {hs:<5} → {int(sp)}%")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ini", help="Windows config.ini 路径")
    ap.add_argument("--sock", default=DEFAULT_SOCK)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--print", dest="do_print", action="store_true",
                    help="显示当前 Linux 侧设置")
    ap.add_argument("--write", metavar="INI",
                    help="直接写入指定配置文件（不经过守护进程，适合安装时使用）")
    args = ap.parse_args()

    if args.do_print:
        st = rpc(args.sock, {"cmd": "status"})
        if not st.get("ok"):
            print("无法读取:", st.get("why"))
            return 1
        cur = {
            "auto_mode": st.get("mode") == "auto",
            "check_interval": st.get("interval_ms"),
            "tolerance": st.get("tolerance"),
            "manual_speed": st.get("manual_speed"),
            "safe_enabled": st.get("safe_enabled"),
            "safe_high": (st.get("safe") or {}).get("high"),
            "safe_low": (st.get("safe") or {}).get("low"),
            "safe_speed": (st.get("safe") or {}).get("speed"),
            "curve": st.get("curve"),
        }
        sm = st.get("smart") or {}
        cur.update({k: sm.get(k) for k in
                    ("enabled", "quiet", "fast", "fast_duration",
                     "rise_threshold", "rise_window")})
        show("当前 Linux 侧设置:", cur)
        return 0

    ini = args.ini or find_ini()
    if not ini:
        print("找不到 Windows config.ini，请用 --ini 指定", file=sys.stderr)
        return 2
    print(f"读取: {ini}")

    cfg = read_windows_ini(ini)
    show("将应用到 Linux 的设置:", cfg)

    if args.dry_run:
        print("\n[dry-run] 未写入")
        return 0

    # ---- 直接写配置文件（不依赖守护进程）----
    if args.write:
        target = args.write
        try:
            sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            from asusfan.engine import CurveRow, load_config, sort_curve
            os.makedirs(os.path.dirname(target) or "/", exist_ok=True)
            c = load_config(target, create_if_missing=True)
            for k, v in cfg.items():
                if k == "curve":
                    c.curve = sort_curve([CurveRow(float(a), float(b), int(s2))
                                          for a, b, s2 in v])
                elif hasattr(c, k):
                    setattr(c, k, v)
            c.path = target
            c.save()
            print(f"\n✓ 已写入 {target}")
            for lo, hi, sp in c.curve:
                hs = "留空" if hi is None or float(hi) >= 999 else f"{float(hi):g}"
                print(f"    {float(lo):>5g} – {hs:<5} → {int(sp)}%")
            return 0
        except Exception as e:                  # noqa: BLE001
            print(f"\n写入 {target} 失败: {e}", file=sys.stderr)
            return 1

    r = rpc(args.sock, {"cmd": "set_config", "config": cfg})
    if not r.get("ok"):
        print("\n应用失败:", r.get("why") or r, file=sys.stderr)
        return 1

    st = r.get("status") or {}
    print("\n✓ 已应用并保存到 /etc/asusfan/config.ini")
    print(f"    模式={st.get('mode')}  温度={st.get('cpu_temp')}°C  "
          f"档位={st.get('last_applied')}  转速={st.get('fan_rpm')} RPM")
    cv = st.get("curve") or []
    print(f"    曲线 {len(cv)} 档:")
    for lo, hi, sp in cv:
        hs = "留空" if hi is None or float(hi) >= 999 else f"{float(hi):g}"
        print(f"        {float(lo):>5g} – {hs:<5} → {int(sp)}%")

    # 检测区间空隙（FS.ahk 语义：落在空隙里的温度会取最后一段）
    gaps = []
    for i in range(len(cv) - 1):
        hi = cv[i][1]
        nxt = cv[i + 1][0]
        if hi is not None and float(hi) < 999 and float(hi) < float(nxt):
            gaps.append((float(hi), float(nxt), int(cv[-1][2])))
    if gaps:
        print()
        print("    ⚠ 曲线存在区间空隙（与 FS.ahk 原始配置一致）:")
        for a, b, sp in gaps:
            print(f"        {a:g}–{b:g}°C 没有对应档位 → 按 FS.ahk 逻辑会取最后一段 {sp}%")
        print("      Windows 侧就是这样配置的(High1=35 而 Low2=40)，所以这里保持一致。")
        print("      若那本意是笔误，可把上一档的\"上限\"改成下一档的\"下限\"来填平。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
