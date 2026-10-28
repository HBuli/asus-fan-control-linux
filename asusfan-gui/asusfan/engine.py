#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
asusfan.engine — 控制引擎（纯逻辑，可单测，不碰硬件）

这是从 Windows 版 FS.ahk 移植的核心决策逻辑：
    读温 → 高温兜底(滞回) → 曲线查表 → 智能安静(安静/快散倍率) → 容差比较 → 下发
所有参数名沿用 Windows 侧 config.ini 的 [General]/[Curve] 命名，方便对照。
"""

from __future__ import annotations

import configparser
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

LOG = logging.getLogger("asusfan.engine")

# --- 与 FS.ahk 一致的默认值与限幅 ---
DEF_CHECK_INTERVAL = 2000
DEF_TOLERANCE = 3
DEF_MANUAL_SPEED = 45
DEF_QUIET_FACTOR = 0.50
DEF_FAST_FACTOR = 1.20
DEF_FAST_DURATION = 120
DEF_RISE_THRESHOLD = 3
DEF_RISE_WINDOW = 180
MIN_QUIET_SPD = 10
DEF_SAFE_ENABLED = 0
DEF_SAFE_HIGH = 85
DEF_SAFE_LOW = 75
DEF_SAFE_SPEED = 100
QUIET_FACTOR_MIN, QUIET_FACTOR_MAX = 0.05, 1.00
FAST_FACTOR_MIN, FAST_FACTOR_MAX = 0.05, 5.00
SPEED_LEVELS = [30, 45, 60, 80, 100]
CURVE_COUNT_MAX = 10

MODE_AUTO = "auto"       # 曲线 + 智能安静
MODE_MANUAL = "manual"   # 固定档位


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
class LooseConfig(configparser.ConfigParser):
    """允许行尾注释，且保留键名大小写。"""

    def get(self, section, option, *, raw=False, vars=None, fallback=configparser._UNSET):
        try:
            v = super().get(section, option, raw=True, vars=vars)
        except (configparser.NoSectionError, configparser.NoOptionError):
            if fallback is not configparser._UNSET:
                return fallback
            raise
        return re.sub(r"\s+#.*$", "", v).strip()


def _b(v, default=False):
    if v is None:
        return default
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _i(v, default=0):
    try:
        return int(float(str(v).strip()))
    except (TypeError, ValueError):
        return default


def _f(v, default=0.0):
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return default


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


@dataclass
class CurveRow:
    low: float
    high: float
    speed: int

    def as_tuple(self):
        return (self.low, self.high, self.speed)


@dataclass
class Config:
    path: str = "/etc/asusfan/config.ini"

    auto_mode: bool = True             # AutoMode
    check_interval: int = DEF_CHECK_INTERVAL
    temp_tolerance: int = DEF_TOLERANCE
    manual_speed: int = DEF_MANUAL_SPEED

    smart_quiet: bool = True           # SmartQuiet
    quiet_factor: float = DEF_QUIET_FACTOR
    fast_factor: float = DEF_FAST_FACTOR
    fast_duration: int = DEF_FAST_DURATION
    rise_threshold: float = DEF_RISE_THRESHOLD
    rise_window: int = DEF_RISE_WINDOW

    sym_enabled: bool = True
    sym_count: int = 12

    safe_enabled: bool = False
    safe_high: float = DEF_SAFE_HIGH
    safe_low: float = DEF_SAFE_LOW
    safe_speed: int = DEF_SAFE_SPEED

    curve: list[CurveRow] = field(default_factory=list)

    # 非 Windows 侧新增：硬件提示（可选）
    cpu_sensor: str = "auto"
    backend_order: str = "auto"
    ec_io: str = ""
    acpi_call_aml: str = ""

    def speed_levels(self) -> list[int]:
        if self.curve:
            return [r.speed for r in self.curve]
        return list(SPEED_LEVELS)

    def save(self) -> None:
        cp = LooseConfig()
        cp.optionxform = str
        cp["General"] = {
            "AutoMode": "1" if self.auto_mode else "0",
            "CheckInterval": str(self.check_interval),
            "TempTolerance": str(self.temp_tolerance),
            "ManualSpeed": str(self.manual_speed),
            "SmartQuiet": "1" if self.smart_quiet else "0",
            "QuietFactor": f"{self.quiet_factor:.2f}",
            "FastFactor": f"{self.fast_factor:.2f}",
            "FastDuration": str(self.fast_duration),
            "RiseThreshold": str(self.rise_threshold),
            "RiseWindow": str(self.rise_window),
            "SymEnabled": "1" if self.sym_enabled else "0",
            "SymCount": str(self.sym_count),
            "SafeGuardEnabled": "1" if self.safe_enabled else "0",
            "SafeGuardHigh": str(int(self.safe_high)),
            "SafeGuardLow": str(int(self.safe_low)),
            "SafeGuardSpeed": str(self.safe_speed),
            "CpuSensor": self.cpu_sensor,
            "BackendOrder": self.backend_order,
        }
        if self.ec_io:
            cp["General"]["EcIo"] = self.ec_io
        if self.acpi_call_aml:
            cp["General"]["AcpiCallAml"] = self.acpi_call_aml
        cp["Curve"] = {"Count": str(len(self.curve))}
        for i, r in enumerate(self.curve, 1):
            cp["Curve"][f"Low{i}"] = f"{r.low:g}"
            cp["Curve"][f"High{i}"] = f"{r.high:g}"
            cp["Curve"][f"Speed{i}"] = str(r.speed)
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            cp.write(f)
        os.replace(tmp, self.path)


def _default_curve() -> list[CurveRow]:
    """与 FS.ahk 的 EnsureConfig 默认曲线一致：0-30=30, 30-45=45, 45-60=60, 60-80=80, 80-=100。"""
    return [
        CurveRow(0, 30, 30), CurveRow(30, 45, 45), CurveRow(45, 60, 60),
        CurveRow(60, 80, 80), CurveRow(80, 999, 100),
    ]


def load_config(path: str, create_if_missing: bool = True) -> Config:
    cp = LooseConfig()
    cp.optionxform = str
    read = cp.read(path, encoding="utf-8")
    cfg = Config(path=path)
    if not read:
        cfg.curve = _default_curve()
        if create_if_missing:
            try:
                cfg.save()
                LOG.info("已生成默认配置: %s", path)
            except OSError as e:
                LOG.warning("无法写入默认配置 %s: %s", path, e)
        return cfg

    g = "General"
    cfg.auto_mode = _b(cp.get(g, "AutoMode", fallback="1"), True)
    cfg.check_interval = max(500, _i(cp.get(g, "CheckInterval", fallback=DEF_CHECK_INTERVAL), DEF_CHECK_INTERVAL))
    cfg.temp_tolerance = max(0, _i(cp.get(g, "TempTolerance", fallback=DEF_TOLERANCE), DEF_TOLERANCE))
    cfg.manual_speed = _clamp(_i(cp.get(g, "ManualSpeed", fallback=DEF_MANUAL_SPEED), DEF_MANUAL_SPEED), 0, 100)

    cfg.smart_quiet = _b(cp.get(g, "SmartQuiet", fallback="1"), True)
    cfg.quiet_factor = _clamp(_f(cp.get(g, "QuietFactor", fallback=DEF_QUIET_FACTOR), DEF_QUIET_FACTOR),
                              QUIET_FACTOR_MIN, QUIET_FACTOR_MAX)
    cfg.fast_factor = _clamp(_f(cp.get(g, "FastFactor", fallback=DEF_FAST_FACTOR), DEF_FAST_FACTOR),
                             FAST_FACTOR_MIN, FAST_FACTOR_MAX)
    cfg.fast_duration = max(1, _i(cp.get(g, "FastDuration", fallback=DEF_FAST_DURATION), DEF_FAST_DURATION))
    cfg.rise_threshold = _clamp(_f(cp.get(g, "RiseThreshold", fallback=DEF_RISE_THRESHOLD), DEF_RISE_THRESHOLD), 0.5, 30)
    cfg.rise_window = max(5, _i(cp.get(g, "RiseWindow", fallback=DEF_RISE_WINDOW), DEF_RISE_WINDOW))

    cfg.sym_enabled = _b(cp.get(g, "SymEnabled", fallback="1"), True)
    cfg.sym_count = _clamp(_i(cp.get(g, "SymCount", fallback=12), 12), 1, 64)

    cfg.safe_enabled = _b(cp.get(g, "SafeGuardEnabled", fallback="0"), False)
    cfg.safe_high = _clamp(_f(cp.get(g, "SafeGuardHigh", fallback=DEF_SAFE_HIGH), DEF_SAFE_HIGH), 30, 120)
    cfg.safe_low = _clamp(_f(cp.get(g, "SafeGuardLow", fallback=DEF_SAFE_LOW), DEF_SAFE_LOW), 20, cfg.safe_high - 1)
    cfg.safe_speed = _clamp(_i(cp.get(g, "SafeGuardSpeed", fallback=DEF_SAFE_SPEED), DEF_SAFE_SPEED), 0, 100)

    cfg.cpu_sensor = cp.get(g, "CpuSensor", fallback="auto").strip() or "auto"
    cfg.backend_order = cp.get(g, "BackendOrder", fallback="auto").strip() or "auto"
    cfg.ec_io = cp.get(g, "EcIo", fallback="").strip()
    cfg.acpi_call_aml = cp.get(g, "AcpiCallAml", fallback="").strip()

    # --- 曲线：兼容 LowN/HighN/SpeedN + Count ---
    rows: list[CurveRow] = []
    if cp.has_section("Curve"):
        count = _i(cp.get("Curve", "Count", fallback="0"), 0)
        n = count if count > 0 else CURVE_COUNT_MAX
        for i in range(1, min(n, CURVE_COUNT_MAX) + 1):
            lo = cp.get("Curve", f"Low{i}", fallback=None)
            hi = cp.get("Curve", f"High{i}", fallback=None)
            sp = cp.get("Curve", f"Speed{i}", fallback=None)
            if sp is None:
                break
            rows.append(CurveRow(_f(lo, 0), _f(hi, 999), _clamp(_i(sp, 50), 0, 100)))
    cfg.curve = rows or _default_curve()
    cfg.curve = sort_curve(cfg.curve)
    return cfg


def sort_curve(rows: list[CurveRow]) -> list[CurveRow]:
    """按 low 升序。

    ★ 保留各段的原始上界 —— 允许区间空隙，与 FS.ahk 的行为一致：
      * FS.ahk 的 GetCurveSpeed 遇到"落在空隙里的温度"会返回**最后一段**的转速
        （例如曲线 0–35→30%、40–45→35% 时，37°C 会取最后一段 80%）
      * 本函数原来会把空隙填平成 0–40→30%，导致 37°C 变成 30%，行为相反
      * 现在只有"上界留空"(None/>=999) 时才用下一段的 low 或 999 兜底

    与 curve_speed() 的匹配逻辑（先命中先返回、落空取最后一段）配合，
    可完全复现 FS.ahk 的曲线求值语义。
    """
    rows = sorted(rows, key=lambda r: r.low)
    fixed: list[CurveRow] = []
    for i, r in enumerate(rows):
        hi = r.high
        if hi is None or float(hi) >= 999:
            hi = rows[i + 1].low if i + 1 < len(rows) else 999.0
        fixed.append(CurveRow(r.low, float(hi), r.speed))
    return fixed


# ---------------------------------------------------------------------------
# 引擎
# ---------------------------------------------------------------------------
@dataclass
class EngineState:
    mode: str = MODE_AUTO               # auto | manual
    cpu_temp: Optional[float] = None
    fan_percent: Optional[int] = None
    fan_rpm: Optional[int] = None
    last_applied: int = -1
    curve_speed: int = 0
    effective_speed: int = 0            # 乘完倍率后的目标
    fast_active: bool = False
    fast_until: float = 0.0
    guard_active: bool = False
    delta_rise: float = 0.0
    reason: str = ""
    error: str = ""
    poll_count: int = 0
    started: float = field(default_factory=time.time)


class Engine:
    """纯逻辑引擎：给它温度，它告诉你要写多少；实际写入由调用方完成。"""

    def __init__(self, cfg: Config, apply_cb=None):
        self.cfg = cfg
        self.apply_cb = apply_cb
        self.state = EngineState(mode=MODE_AUTO if cfg.auto_mode else MODE_MANUAL)
        self.history: list[tuple[float, float]] = []   # (monotonic, temp)
        self._lock = threading.Lock()

    # -- 曲线 ---------------------------------------------------------------
    def curve_speed(self, temp: float) -> int:
        """取温度落在哪一段。

        三种情况：
          * 低于第一段下界  → 用第一段的转速
          * 落在某一段内     → 用该段的转速
          * 落在两段之间的空隙（曲线没覆盖到的温度区间）→ 用**前一段**的转速
          * 高于最后一段上界 → 用最后一段的转速

        关于空隙的处理：以前的实现是"找不到就返回最后一段"，
        结果 36~39°C 这种掉进空隙的温度会直接跳到最高档（80%），
        明显不合理。改成用前一段更符合直觉 —— 38°C 还没到 40°C，
        就该沿用 35°C 那一档的转速。
        """
        rows = self.cfg.curve
        if not rows:
            return self.cfg.manual_speed
        if temp < rows[0].low:
            return rows[0].speed

        prev_speed = rows[0].speed
        for r in rows:
            if r.low <= temp < r.high:
                return r.speed
            if temp < r.low:
                # 温度落在这一段之前 → 说明卡在空隙里，沿用上一段
                return prev_speed
            prev_speed = r.speed
        return rows[-1].speed

    # -- 决策 ---------------------------------------------------------------
    def decide(self, temp: Optional[float], now: Optional[float] = None) -> tuple[Optional[int], str]:
        """返回 (目标转速%, 原因)。None = 本轮不下发。

        严格对齐 FS.ahk 的 PollTemp()：
          * 兜底状态机只在"智能安静开启 且 兜底开关开启"时运行，否则强制清零
          * 兜底期间仍然维护升温滑窗（方便退出兜底后立刻判断）
          * 兜底目标不叠加任何倍率
          * 安静 = max(round(base*QuietFactor), MIN_QUIET_SPD)
            快散 = min(round(base*FastFactor), 100)
          * 非智能安静时目标 = 曲线值，不做任何倍率
        """
        now = time.monotonic() if now is None else now
        cfg = self.cfg
        st = self.state
        st.cpu_temp = temp

        if temp is None:
            st.reason = "温度读取失败"
            return None, st.reason

        # 手动模式：固定档位
        if st.mode == MODE_MANUAL:
            st.curve_speed = 0
            st.effective_speed = cfg.manual_speed
            st.guard_active = False
            st.reason = f"手动 {cfg.manual_speed}%"
            return cfg.manual_speed, st.reason

        base = self.curve_speed(temp)
        st.curve_speed = base

        # ---- 温度安全兜底状态机（仅智能安静模式下启用）----
        if cfg.smart_quiet and cfg.safe_enabled:
            if not st.guard_active and temp >= cfg.safe_high:
                st.guard_active = True
                LOG.warning("安全兜底触发: %.1f°C >= %.0f°C → 强制 %d%%",
                            temp, cfg.safe_high, cfg.safe_speed)
            elif st.guard_active and temp <= cfg.safe_low:
                st.guard_active = False
                LOG.info("温度回落至 %.1f°C <= %.0f°C，恢复智能安静", temp, cfg.safe_low)
        else:
            st.guard_active = False

        # ---- 快速升温滑窗（兜底期间也维护）----
        if cfg.smart_quiet:
            window = cfg.rise_window
            self.history.append((now, temp))
            self.history = [(t, v) for t, v in self.history if now - t <= window]
            min_t = min(v for _, v in self.history)
            delta = temp - min_t
            st.delta_rise = delta
            if delta >= cfg.rise_threshold:
                new_until = now + cfg.fast_duration
                if new_until > st.fast_until:
                    st.fast_until = new_until
                # 触发后清空历史，避免持续重复触发
                self.history = [(now, temp)]
        else:
            self.history = []
            st.fast_until = 0.0
            st.delta_rise = 0.0

        st.fast_active = st.fast_until > now

        # ---- 目标转速 ----
        if cfg.smart_quiet and st.guard_active:
            target = cfg.safe_speed
            st.reason = f"兜底 {cfg.safe_speed}% ({temp:.0f}°C)"
        elif cfg.smart_quiet:
            if st.fast_active:
                target = min(round(base * cfg.fast_factor), 100)
                st.reason = f"快散 {base}%×{cfg.fast_factor:.2f}={target}% ({temp:.0f}°C)"
            else:
                target = max(round(base * cfg.quiet_factor), MIN_QUIET_SPD)
                st.reason = f"安静 {base}%×{cfg.quiet_factor:.2f}={target}% ({temp:.0f}°C)"
        else:
            target = base
            st.reason = f"自动 {base}% ({temp:.0f}°C)"

        target = _clamp(int(target), 0, 100)
        st.effective_speed = target
        return target, st.reason

    # -- 容差比较 + 下发 ----------------------------------------------------
    def tick(self, temp: Optional[float], now: Optional[float] = None,
             force: bool = False) -> bool:
        """一个控制周期。返回是否真的下发了命令。

        容差判据与 FS.ahk 一致：g_LastApplied = -1 或 |target - last| > 容差。
        """
        with self._lock:
            st = self.state
            st.poll_count += 1
            target, reason = self.decide(temp, now)
            st.reason = reason
            if target is None:
                return False
            target = _clamp(int(target), 0, 100)
            if not force and st.last_applied >= 0 and abs(target - st.last_applied) <= self.cfg.temp_tolerance:
                return False
            if self.apply_cb is None:
                st.last_applied = target
                return True
            ok = bool(self.apply_cb(target))
            if ok:
                st.last_applied = target
                st.error = ""
            else:
                st.error = f"写入 {target}% 失败"
            return ok

    # -- 模式切换 -----------------------------------------------------------
    def set_mode(self, mode: str) -> None:
        with self._lock:
            self.state.mode = MODE_MANUAL if mode == "manual" else MODE_AUTO
            self.state.last_applied = -1      # 强制下一轮必写
            self.history.clear()
            self.state.fast_until = 0.0

    def set_manual_speed(self, speed: int) -> None:
        with self._lock:
            self.cfg.manual_speed = _clamp(int(speed), 0, 100)
            self.state.mode = MODE_MANUAL
            self.state.last_applied = -1

    def force_apply(self, percent: int) -> bool:
        with self._lock:
            if self.apply_cb is None:
                return False
            ok = bool(self.apply_cb(_clamp(int(percent), 0, 100)))
            if ok:
                self.state.last_applied = _clamp(int(percent), 0, 100)
            return ok

    def snapshot(self) -> dict:
        st = self.state
        return {
            "mode": st.mode,
            "cpu_temp": st.cpu_temp,
            "fan_percent": st.fan_percent,
            "fan_rpm": st.fan_rpm,
            "curve_speed": st.curve_speed,
            "effective_speed": st.effective_speed,
            "last_applied": st.last_applied,
            "fast_active": st.fast_until > time.monotonic(),
            "guard_active": st.guard_active,
            "delta_rise": round(st.delta_rise, 2),
            "reason": st.reason,
            "error": st.error,
            "poll_count": st.poll_count,
            "uptime": round(time.time() - st.started, 1),
            "config": self.cfg.path,
            "curve": [[r.low, r.high, r.speed] for r in self.cfg.curve],
            "safe": {"enabled": self.cfg.safe_enabled, "high": self.cfg.safe_high,
                     "low": self.cfg.safe_low, "speed": self.cfg.safe_speed},
            "smart": {"enabled": self.cfg.smart_quiet, "quiet": self.cfg.quiet_factor,
                      "fast": self.cfg.fast_factor, "fast_duration": self.cfg.fast_duration,
                      "rise_threshold": self.cfg.rise_threshold, "rise_window": self.cfg.rise_window},
            "manual_speed": self.cfg.manual_speed,
            "check_interval": self.cfg.check_interval,
            "tolerance": self.cfg.temp_tolerance,
        }
