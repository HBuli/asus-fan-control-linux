#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
asusfanctl.py — 华硕笔记本风扇守护进程（Arch Linux）

功能对齐 Windows 侧 AutoHotkey + AsusFanControl.exe 方案：
  读温度 / 读转速 / 写转速 / 手动档位 / 温控曲线 / 智能安静倍率 /
  快散叠加 / 高温兜底（滞回）/ systemd 常驻 / journald 可观测

设计要点
  * 后端可插拔，自动探测优先级：
      1) hwmon  : /sys/class/hwmon/*/pwm1                     （通用，最好）
      2) wmi     : /sys/kernel/debug/asus-wmi → DEVS/DSTS      （与 Windows 版同源）
      3) acpi_call: /proc/acpi/call                            （备用）
      4) none    : 只读监视，绝不写硬件                        （安全回退）
  * 任何异常都不会让风扇停在错误状态：进程退出/收到信号时恢复 BIOS 自动模式。
  * 一份配置文件复用 Windows 的 config.ini 结构（[General] / [Curve]）。

用法
  asusfanctl.py --daemon -c /etc/asusfanctl/config.ini   # 常驻
  asusfanctl.py status                                   # 查询运行中的守护进程
  asusfanctl.py mode smart                               # 切模式
  asusfanctl.py level 3                                  # 手动档位（旧 [Levels] 或新 [Curve]）
  asusfanctl.py speed 60                                 # 手动百分比
  asusfanctl.py reload                                   # 重载配置
  asusfanctl.py probe                                    # 打印后端探测结果后退出
  asusfanctl.py once -c ...                              # 单次决策（调试用，不写硬件加 --dry-run）
"""

from __future__ import annotations

import argparse
import configparser
import errno
import glob
import json
import logging
import os
import re
import signal
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

LOG = logging.getLogger("asusfanctl")

DEFAULT_SOCKET = "/run/asusfanctl.sock"
DEFAULT_CONFIG = "/etc/asusfanctl/config.ini"

# ---------------------------------------------------------------------------
# 华硕 WMI 设备 ID（来自 include/linux/platform_data/x86/asus-wmi.h）
# ---------------------------------------------------------------------------
DEVID_FAN_CTRL = 0x00110013       # CPU_FAN_CTRL  —— Windows 版 --set-fan-speeds 同源
DEVID_GPU_FAN_CTRL = 0x00110014
DEVID_MID_FAN_CTRL = 0x00110031
DEVID_FAN_BOOST_MODE = 0x00110018
DEVID_CPU_FAN_CURVE = 0x00110024
DEVID_THERMAL_CTRL = 0x00120094
DEVID_THROTTLE_THERMAL_POLICY = 0x00120075

DSTS_PRESENCE_BIT = 0x00010000
ASUS_UNSUPPORTED = 0xFFFFFFFE  # 无符号比较用


# ---------------------------------------------------------------------------
# 温度读取
# ---------------------------------------------------------------------------
@dataclass
class Sensor:
    path: str
    name: str
    label: str

    def read(self) -> Optional[float]:
        try:
            with open(self.path) as f:
                raw = f.read().strip()
            v = int(raw)
        except (OSError, ValueError):
            return None
        # hwmon 温度统一为毫摄氏度
        return v / 1000.0


def discover_sensors() -> list[Sensor]:
    out: list[Sensor] = []
    for hw in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        try:
            with open(os.path.join(hw, "name")) as f:
                name = f.read().strip()
        except OSError:
            continue
        for t in sorted(glob.glob(os.path.join(hw, "temp*_input"))):
            label = os.path.basename(t)
            lab_file = t.replace("_input", "_label")
            if os.path.exists(lab_file):
                try:
                    with open(lab_file) as f:
                        label = f.read().strip()
                except OSError:
                    pass
            out.append(Sensor(path=t, name=name, label=label))
    for tz in sorted(glob.glob("/sys/class/thermal/thermal_zone*")):
        try:
            with open(os.path.join(tz, "type")) as f:
                name = f.read().strip()
        except OSError:
            continue
        out.append(Sensor(path=os.path.join(tz, "temp"), name=f"thermal:{name}", label="zone"))
    return out


def pick_cpu_sensor(sensors: list[Sensor], prefer: str) -> Optional[Sensor]:
    """按优先级挑一个 CPU 温度源。prefer 可为 auto / 传感器名 / 完整路径。"""
    if prefer and prefer != "auto":
        if prefer.startswith("/"):
            for s in sensors:
                if s.path == prefer:
                    return s
            return None
        for s in sensors:
            if s.name == prefer:
                return s
        LOG.warning("配置的 cpu_sensor=%s 未找到，回退 auto", prefer)

    # 优先级：k10temp(Tctl, AMD) / coretemp(Intel) / zenpower / acpitz
    for want in ("k10temp", "coretemp", "zenpower", "cpu_thermal", "acpitz"):
        for s in sensors:
            if s.name == want:
                return s
    # 再退一步：名字里带 cpu
    for s in sensors:
        if "cpu" in s.name.lower():
            return s
    return sensors[0] if sensors else None


# ---------------------------------------------------------------------------
# 后端
# ---------------------------------------------------------------------------
class FanBackend:
    name = "none"
    writable = False
    max_raw = 255          # 原始值量程（0..max_raw）
    source = "-"

    def read_percent(self) -> Optional[int]:
        return None

    def read_rpm(self) -> Optional[int]:
        return None

    def write_percent(self, percent: int) -> bool:
        raise NotImplementedError

    def set_auto(self) -> bool:
        """交还 BIOS/EC 自动控制（退出或发生错误时的安全动作）。"""
        return False

    def describe(self) -> dict:
        return {"backend": self.name, "writable": self.writable,
                "source": self.source, "max_raw": self.max_raw}


class NoneBackend(FanBackend):
    """只读/无控制。保证进程可跑但绝不写硬件。"""
    name = "none"

    def write_percent(self, percent: int) -> bool:
        return False


class HwmonBackend(FanBackend):
    """标准 hwmon pwm 接口。pwm1_enable=1 手动，=2 自动。"""
    name = "hwmon"

    def __init__(self, pwm: str, fan_input: Optional[str], max_raw: int = 255):
        self.pwm = pwm
        self.pwm_enable = pwm + "_enable"
        self.fan_input = fan_input
        self.max_raw = max_raw
        self.source = pwm
        self.writable = os.access(pwm, os.W_OK)
        self._user_mode = False
        # 若支持 pwm_enable，进入手动
        if self.writable and os.path.exists(self.pwm_enable):
            self._write_file(self.pwm_enable, "1")
            self._user_mode = True

    @staticmethod
    def _write_file(path: str, value: str) -> bool:
        try:
            with open(path, "w") as f:
                f.write(value)
            return True
        except OSError as e:
            LOG.error("写入 %s 失败: %s", path, e)
            return False

    def read_percent(self) -> Optional[int]:
        try:
            with open(self.pwm) as f:
                raw = int(f.read().strip())
        except (OSError, ValueError):
            return None
        return round(raw * 100 / self.max_raw)

    def read_rpm(self) -> Optional[int]:
        if not self.fan_input:
            return None
        try:
            with open(self.fan_input) as f:
                return int(f.read().strip())
        except (OSError, ValueError):
            return None

    def write_percent(self, percent: int) -> bool:
        raw = round(max(0, min(100, percent)) * self.max_raw / 100)
        if not self.writable:
            return False
        if os.path.exists(self.pwm_enable) and not self._user_mode:
            self._write_file(self.pwm_enable, "1")
            self._user_mode = True
        return self._write_file(self.pwm, str(raw))

    def set_auto(self) -> bool:
        if os.path.exists(self.pwm_enable):
            ok = self._write_file(self.pwm_enable, "2")
            self._user_mode = False
            return ok
        return False


class DebugfsWmiBackend(FanBackend):
    """通过 asus-wmi 的 debugfs 节点调用 WMI DEVS/DSTS。

    /sys/kernel/debug/asus-nb-wmi/{dev_id,ctrl_param,method_id,devs,dsts,call}
      写 dev_id / ctrl_param，然后 *读* devs 触发 DEVS(dev_id, ctrl_param)，
      读 dsts 触发 DSTS(dev_id)。与 Windows 版 AsusFanControl.exe 同一 ACPI 路径。
    量程 0..100（百分比），BUSY/UNSUPPORTED 时返回错误。

    注意：debugfs 目录名取自驱动的 platform driver name，不同内核/机型可能是
    asus-wmi 或 asus-nb-wmi；构造时会自动在两者间挑选存在的那个。
    本机实测：DSTS 对全部风扇 dev_id 返回 0xFFFFFFFE（BIOS 未实现），
    因此本后端会探测失败并自动让位给 ec 后端。
    """
    name = "wmi-debugfs"
    max_raw = 100
    UNSUPPORTED = 0xFFFFFFFE

    def __init__(self, dev_id: int = DEVID_FAN_CTRL, root: str = ""):
        self.root = root or self._find_root()
        self.dev_id = dev_id
        self.source = f"{self.root} DEVS(0x{dev_id:08X})"
        self._lock = threading.Lock()
        self.writable = bool(self.root) and os.access(self.root, os.W_OK)
        self.present = self._probe()

    @staticmethod
    def _find_root() -> str:
        for cand in ("/sys/kernel/debug/asus-nb-wmi", "/sys/kernel/debug/asus-wmi"):
            if os.path.isdir(cand):
                return cand
        return "/sys/kernel/debug/asus-nb-wmi"

    # -- 底层 ---------------------------------------------------------------
    def _write(self, node: str, value: str) -> bool:
        try:
            with open(os.path.join(self.root, node), "w") as f:
                f.write(value)
            return True
        except OSError as e:
            LOG.debug("debugfs 写 %s 失败: %s", node, e)
            return False

    def _read(self, node: str) -> Optional[str]:
        try:
            with open(os.path.join(self.root, node)) as f:
                return f.read().strip()
        except OSError as e:
            LOG.debug("debugfs 读 %s 失败: %s", node, e)
            return None

    @staticmethod
    def _parse(ret: Optional[str]) -> Optional[int]:
        if not ret:
            return None
        m = re.search(r"=\s*(0x[0-9a-fA-F]+|\d+)", ret)
        if not m:
            return None
        try:
            return int(m.group(1), 0)
        except ValueError:
            return None

    def dsts(self, dev_id: Optional[int] = None) -> Optional[int]:
        with self._lock:
            self._write("dev_id", f"0x{dev_id if dev_id is not None else self.dev_id:08X}")
            return self._parse(self._read("dsts"))

    def devs(self, param: int, dev_id: Optional[int] = None) -> Optional[int]:
        with self._lock:
            self._write("dev_id", f"0x{dev_id if dev_id is not None else self.dev_id:08X}")
            self._write("ctrl_param", str(int(param)))
            return self._parse(self._read("devs"))

    # -- 能力探测 -----------------------------------------------------------
    def _probe(self) -> bool:
        if not os.path.isdir(self.root):
            LOG.info("debugfs 节点 %s 不存在（挂载: mount -t debugfs none /sys/kernel/debug）", self.root)
            return False
        if not self.writable:
            LOG.info("debugfs 节点 %s 存在但不可写（需要 root）", self.root)
            return False
        ret = self.dsts(self.dev_id)
        if ret is None:
            LOG.warning("无法读取 DSTS(0x%08X)", self.dev_id)
            return False
        if ret == self.UNSUPPORTED or not (ret & DSTS_PRESENCE_BIT):
            LOG.warning("DSTS(0x%08X)=0x%08X 表明 BIOS 未实现该功能；"
                        "本后端暂不可用（可试 --dev-id 0x00110014/0x00110031）",
                        self.dev_id, ret)
            return False
        LOG.info("WMI DEVS 后端可用: DSTS(0x%08X)=0x%08X", self.dev_id, ret)
        return True

    # -- 接口 ---------------------------------------------------------------
    def read_percent(self) -> Optional[int]:
        # 旧 FAN_CTRL 的 DSTS 返回值: 0x10001/0x10002/0x10003 == 低/中/高速
        ret = self.dsts()
        if ret is None:
            return None
        v = ret & 0xFF
        if v in (1, 2, 3):
            return {1: 33, 2: 66, 3: 100}[v]
        if v == 0:
            return None  # 自动模式，转速由 EC 决定
        return None

    def write_percent(self, percent: int) -> bool:
        p = max(0, min(100, int(percent)))
        ret = self.devs(p)
        if ret is None:
            LOG.error("DEVS(0x%08X, %d) 调用失败", self.dev_id, p)
            return False
        if ret == self.UNSUPPORTED:
            LOG.error("DEVS(0x%08X, %d) 返回 UNSUPPORTED", self.dev_id, p)
            return False
        # 老机型返回 1 表示成功
        if ret in (0, 1):
            return True
        LOG.debug("DEVS 返回 0x%08X（视作成功）", ret)
        return True

    def set_auto(self) -> bool:
        return self.write_percent(0)


class AcpiCallBackend(FanBackend):
    """备用：直接 ACPI AML 调用。默认关闭，需在配置里显式启用。

    WMI 的 ACPI 方法签名依赖机型（WQxx 或 WMID），且需 _WDG 里的 GUID 索引，
    因此这里必须由用户填入实测可用的 AML 模板。写错值不会烧硬件，但可能无效。
    """
    name = "acpi_call"
    max_raw = 100

    def __init__(self, aml_template: str):
        self.template = aml_template
        self.source = "acpi_call"
        self.writable = os.access("/proc/acpi/call", os.W_OK)
        if not self.writable:
            LOG.warning("acpi_call 不可用（/proc/acpi/call）")

    def write_percent(self, percent: int) -> bool:
        if not self.writable:
            return False
        aml = self.template.replace("{percent}", str(int(percent)))
        try:
            with open("/proc/acpi/call", "w") as f:
                f.write(aml)
            with open("/proc/acpi/call") as f:
                ret = f.read().strip()
        except OSError as e:
            LOG.error("acpi_call 失败: %s", e)
            return False
        LOG.debug("acpi_call 返回 %s", ret)
        return "Error" not in ret

    def set_auto(self) -> bool:
        return self.write_percent(0)


class EcBackend(FanBackend):
    """通过 EC 直接控制风扇 —— 复刻 DSDT 里的 FANL/GQFS（本机唯一可行路径）。

    DSDT 原文：
        Method (FANL, 1) { ^^PCI0.SBRG.EC0.QFAN = Arg0; ECD2 (0x72, 0xB4) }
        Method (GQFS, 0) { Local0 = 0x00030000; Local0 |= (QFAN & 0x0F); }
    QFAN 位于 EC RAM 偏移 0x61，低 4 位有效（0..15）。
    ECD2 的展开见 ecfan.py 头部注释，本类逐字复刻（含 EC 忙等待）。

    为什么这是首选而不是 acpi_call：不需要编译内核模块，只需要 ec_sys 的
    debugfs 接口（modprobe ec_sys write_support=1），且行为与 BIOS 自己的
    FANL 完全一致，EC 的时序/锁定由我们自己按 DSDT 实现。
    """
    name = "ec"
    max_raw = 15

    QFAN = 0x61
    EC_DATA = 0x62
    EC_SC = 0x66
    IBF = 0x02
    OSDT = 0xBD
    ECD2_CMD = 0x72
    ECD2_DATA = 0xB4
    TIMEOUT_S = 2.0

    def __init__(self, io_path: str = "/sys/kernel/debug/ec/ec0/io",
                 auto_zero_is_auto: bool = True):
        self.io_path = io_path
        self.auto_zero = auto_zero_is_auto
        self.source = io_path
        self.writable = False
        self.present = False
        self._lock = threading.Lock()
        self._fd = None
        self._auto_value = 0
        if not os.path.exists(io_path):
            LOG.info("EC 接口 %s 不存在（modprobe ec_sys write_support=1 可启用）", io_path)
            return
        try:
            self._fd = open(io_path, "r+b", buffering=0)
        except OSError as e:
            LOG.info("EC 接口 %s 打不开: %s（需要 root）", io_path, e)
            return
        self.writable = True
        osdt = self._rm(self.OSDT)
        if osdt != 1:
            LOG.warning("EC OSDT(0x%02X)=%s，ECD2 可能不生效，风扇写入或无效", self.OSDT, osdt)
        self._auto_value = self._rm(self.QFAN) & 0x0F
        self.present = True
        LOG.info("EC 后端可用: %s 当前 QFAN=%d", io_path, self._auto_value)

    # -- 底层（与 ecfan.py 一致）--------------------------------------------
    def _rm(self, off: int) -> int:
        with open(self.io_path, "rb", buffering=0) as f:
            f.seek(off)
            b = f.read(1)
        if not b:
            raise OSError(f"读取 EC 0x{off:02x} 失败")
        return b[0]

    def _wm(self, off: int, val: int) -> None:
        self._fd.seek(off)
        self._fd.write(bytes([val & 0xFF]))
        self._fd.flush()

    def _wait_idle(self, tag: str = "") -> bool:
        deadline = time.monotonic() + self.TIMEOUT_S
        while time.monotonic() < deadline:
            if not (self._rm(self.EC_SC) & self.IBF):
                return True
            time.sleep(0.01)
        LOG.error("EC 忙等待超时（%s）", tag)
        return False

    def _ecd2(self, cmd: int, data: int) -> bool:
        if not self._wait_idle("pre"):
            return False
        self._wm(self.EC_SC, cmd)
        if not self._wait_idle("cmd"):
            return False
        self._wm(self.EC_DATA, data)
        return self._wait_idle("data")

    # -- 接口 ---------------------------------------------------------------
    def _pct_to_raw(self, percent: int) -> int:
        return max(0, min(self.max_raw, round(max(0, min(100, percent)) * self.max_raw / 100)))

    def _raw_to_pct(self, raw: int) -> int:
        return round(raw * 100 / self.max_raw)

    def read_percent(self) -> Optional[int]:
        if not self.present:
            return None
        return self._raw_to_pct(self._rm(self.QFAN) & 0x0F)

    def write_percent(self, percent: int) -> bool:
        if not self.writable:
            return False
        raw = self._pct_to_raw(percent)
        with self._lock:
            try:
                self._wm(self.QFAN, raw)
                if not self._ecd2(self.ECD2_CMD, self.ECD2_DATA):
                    return False
                # 立即回读校验（BIOS/EC 可能拒绝）
                back = self._rm(self.QFAN) & 0x0F
                if back != raw:
                    LOG.warning("EC 回读不一致：写 %d 实际 %d（可能被 EC 自动控制覆盖）", raw, back)
                    return False
            except OSError as e:
                LOG.error("EC 写入失败: %s", e)
                return False
        return True

    def set_auto(self) -> bool:
        """交还自动：写回启动时读到的那个值（本机为 0，即 EC 自动控制）。"""
        if not self.writable:
            return False
        return self.write_percent(0) if self.auto_zero else True


def build_backend(cfg: "Config") -> FanBackend:
    order = [b.strip() for b in cfg.backend_order.split(",") if b.strip()]
    for kind in order:
        if kind == "hwmon":
            for pat in cfg.hwmon_pwm_globs:
                for pwm in sorted(glob.glob(pat)):
                    if not os.path.exists(pwm):
                        continue
                    fans = glob.glob(os.path.join(os.path.dirname(pwm), "fan*_input"))
                    be = HwmonBackend(pwm, fans[0] if fans else None, cfg.hwmon_max_raw)
                    if be.writable:
                        LOG.info("使用 hwmon 后端: %s", pwm)
                        return be
                    LOG.debug("hwmon %s 不可写", pwm)
        elif kind == "wmi":
            for did in cfg.wmi_dev_ids:
                be = DebugfsWmiBackend(did, cfg.wmi_debugfs_root)
                if be.present and be.writable:
                    LOG.info("使用 WMI debugfs 后端: DEVS(0x%08X)", did)
                    return be
        elif kind == "ec":
            be = EcBackend(cfg.ec_io_path)
            if be.present and be.writable:
                LOG.info("使用 EC 后端: %s（复刻 DSDT FANL/GQFS）", cfg.ec_io_path)
                return be
        elif kind == "acpi_call":
            if cfg.acpi_call_aml:
                be = AcpiCallBackend(cfg.acpi_call_aml)
                if be.writable:
                    return be
        elif kind == "none":
            break
    LOG.warning("没有可用写后端 → 进入只读监视模式（不会碰硬件）")
    return NoneBackend()


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
class CommentedConfigParser(configparser.ConfigParser):
    """允许行尾注释（configparser 默认只支持整行注释）。

    注意：不受 inline_comment_prefixes 影响，否则值里含 '#' 会被截断。
    """

    def get(self, section, option, *, raw=False, vars=None, fallback=configparser._UNSET):
        try:
            v = super().get(section, option, raw=True, vars=vars)
        except (configparser.NoSectionError, configparser.NoOptionError):
            if fallback is not configparser._UNSET:
                return fallback
            raise
        return strip_inline_comment(v)


_INLINE_COMMENT = re.compile(r"\s+#.*$")


def strip_inline_comment(value: str) -> str:
    """去掉行尾 ' # 注释'，保留值本身。"""
    if value is None:
        return value
    return _INLINE_COMMENT.sub("", value).strip()


def _get(cp, section, key, default):
    try:
        return cp.get(section, key)
    except (configparser.NoSectionError, configparser.NoOptionError):
        return default


def _getfloat(cp, section, key, default):
    try:
        return float(_get(cp, section, key, default))
    except (TypeError, ValueError):
        return default


def _getint(cp, section, key, default):
    try:
        return int(float(_get(cp, section, key, default)))
    except (TypeError, ValueError):
        return default


def _getbool(cp, section, key, default):
    v = _get(cp, section, key, None)
    if v is None:
        return default
    v = str(v).strip().lower()
    if v in ("1", "yes", "true", "on", "是", "开"):
        return True
    if v in ("0", "no", "false", "off", "否", "关"):
        return False
    LOG.warning("配置 %s/%s=%r 不是布尔值，使用默认 %s", section, key, v, default)
    return default


def parse_curve(cp) -> list[tuple[float, float, int]]:
    """返回按上限升序的 [(t_min, t_max, pct)]，最后一段 t_max=inf。"""
    rows: list[tuple[float, float, int]] = []
    if cp.has_section("Curve"):
        loose: list[tuple[float, int]] = []
        for key, val in cp.items("Curve", raw=True):
            k = key.strip().lower()
            m = re.match(r"^(?:seg|point|level)?\s*(\d+)$", k)
            if not m:
                continue
            idx = int(m.group(1))
            s = strip_inline_comment(val)
            # 支持 "0-30=30" / "30-45:45" / "80-=100" / 仅 "45"（旧 Levels 风格）
            m2 = re.match(r"^\s*(-?[\d.]+)\s*[-~]\s*([\d.]*)\s*[=:]\s*(\d+)\s*$", s)
            if m2:
                lo = float(m2.group(1))
                hi = float(m2.group(2)) if m2.group(2) else float("inf")
                rows.append((lo, hi, int(m2.group(3))))
                continue
            m3 = re.match(r"^\s*(\d+)\s*$", s)
            if m3:
                loose.append((float(idx), float(m3.group(1))))
        if not rows and loose:
            # 旧 [Levels] 语义：档位 i -> 百分比；曲线取中点温度
            loose.sort()
            bounds = [0.0] + [30.0 * (i + 1) for i in range(len(loose))]
            for i, (_, pct) in enumerate(loose):
                rows.append((bounds[i], bounds[i + 1], int(pct)))
    rows.sort(key=lambda r: r[0])
    # 修正区间：确保连续、最后一段上界为 inf
    fixed: list[tuple[float, float, int]] = []
    for i, (lo, hi, pct) in enumerate(rows):
        if i + 1 < len(rows):
            hi = rows[i + 1][0]
        else:
            hi = float("inf")
        fixed.append((lo, hi, pct))
    return fixed


@dataclass
class Config:
    path: str = DEFAULT_CONFIG
    # General
    interval_ms: int = 5000
    tolerance: float = 3.0
    cpu_sensor: str = "auto"
    mode: str = "smart"          # off | manual | curve | smart
    # Manual
    manual_percent: int = 45
    # Smart
    quiet_multiplier: float = 0.50
    fast_multiplier: float = 1.20
    fast_duration_s: int = 120
    heat_window_s: int = 180
    heat_threshold_c: float = 3.0
    # Fallback
    fallback_enabled: bool = False
    fallback_high_c: float = 85.0
    fallback_low_c: float = 75.0
    fallback_percent: int = 100
    sensor_fail_count: int = 3        # 连续读温失败 N 次 → 强制 fallback
    # Backend
    # ec 放在最前：本机实测只有 EC 路线可行，且它最不依赖内核特性。
    backend_order: str = "hwmon,ec,wmi,acpi_call,none"
    hwmon_pwm_globs: list[str] = field(default_factory=lambda: [
        "/sys/devices/platform/asus-nb-wmi/hwmon/hwmon*/pwm1",
        "/sys/class/hwmon/hwmon*/pwm1",
    ])
    hwmon_max_raw: int = 255
    wmi_debugfs_root: str = ""          # 空 = 自动在 asus-nb-wmi / asus-wmi 间选择
    wmi_dev_ids: list[int] = field(default_factory=lambda: [DEVID_FAN_CTRL])
    ec_io_path: str = "/sys/kernel/debug/ec/ec0/io"
    acpi_call_aml: str = ""
    # Socket / 日志
    socket_path: str = DEFAULT_SOCKET
    verbose: bool = False
    curve: list[tuple[float, float, int]] = field(default_factory=list)
    manual_levels: list[tuple[str, int]] = field(default_factory=list)

    def curve_lookup(self, temp_c: float) -> int:
        if not self.curve:
            return 0
        for lo, hi, pct in self.curve:
            if lo <= temp_c < hi:
                return pct
        return self.curve[-1][2]

    def reload(self) -> None:
        new = load_config(self.path)
        self.__dict__.update(new.__dict__)


def load_config(path: str) -> Config:
    cp = CommentedConfigParser()
    cp.optionxform = str  # 保留键名大小写（[Curve] 用数字键）
    read = cp.read(path, encoding="utf-8")
    cfg = Config(path=path)
    if not read:
        LOG.error("配置文件 %s 不存在或不可读，使用内置默认值", path)
        return cfg

    cfg.interval_ms = max(200, _getint(cp, "General", "interval_ms", cfg.interval_ms))
    cfg.tolerance = max(0.0, _getfloat(cp, "General", "tolerance", cfg.tolerance))
    cfg.cpu_sensor = _get(cp, "General", "cpu_sensor", cfg.cpu_sensor).strip()
    cfg.mode = _get(cp, "General", "mode", cfg.mode).strip().lower()
    cfg.manual_percent = max(0, min(100, _getint(cp, "General", "manual_percent", cfg.manual_percent)))

    cfg.quiet_multiplier = max(0.05, min(1.0, _getfloat(cp, "Smart", "quiet_multiplier", cfg.quiet_multiplier)))
    cfg.fast_multiplier = max(0.05, min(5.0, _getfloat(cp, "Smart", "fast_multiplier", cfg.fast_multiplier)))
    cfg.fast_duration_s = max(10, _getint(cp, "Smart", "fast_duration_s", cfg.fast_duration_s))
    cfg.heat_window_s = max(10, _getint(cp, "Smart", "heat_window_s", cfg.heat_window_s))
    cfg.heat_threshold_c = max(1.0, _getfloat(cp, "Smart", "heat_threshold_c", cfg.heat_threshold_c))

    cfg.fallback_enabled = _getbool(cp, "Fallback", "enabled", cfg.fallback_enabled)
    cfg.fallback_high_c = _getfloat(cp, "Fallback", "high_c", cfg.fallback_high_c)
    cfg.fallback_low_c = _getfloat(cp, "Fallback", "low_c", cfg.fallback_low_c)
    if cfg.fallback_low_c >= cfg.fallback_high_c:
        LOG.warning("Fallback low_c >= high_c，收回为 high-10")
        cfg.fallback_low_c = cfg.fallback_high_c - 10
    cfg.fallback_percent = max(0, min(100, _getint(cp, "Fallback", "percent", cfg.fallback_percent)))
    cfg.sensor_fail_count = max(1, _getint(cp, "Fallback", "sensor_fail_count", cfg.sensor_fail_count))

    cfg.backend_order = _get(cp, "Backend", "order", cfg.backend_order).strip()
    globs = _get(cp, "Backend", "hwmon_pwm", "").strip()
    if globs:
        cfg.hwmon_pwm_globs = [g.strip() for g in globs.split(",") if g.strip()]
    cfg.hwmon_max_raw = max(1, _getint(cp, "Backend", "hwmon_max_raw", cfg.hwmon_max_raw))
    cfg.wmi_debugfs_root = _get(cp, "Backend", "wmi_debugfs_root", cfg.wmi_debugfs_root).strip()
    ids = _get(cp, "Backend", "wmi_dev_ids", "").strip()
    if ids:
        parsed = []
        for x in ids.split(","):
            x = x.strip()
            if x:
                parsed.append(int(x, 0))
        if parsed:
            cfg.wmi_dev_ids = parsed
    cfg.ec_io_path = _get(cp, "Backend", "ec_io", cfg.ec_io_path).strip()
    cfg.acpi_call_aml = _get(cp, "Backend", "acpi_call_aml", "").strip()

    cfg.socket_path = _get(cp, "General", "socket", cfg.socket_path).strip()
    cfg.verbose = _getbool(cp, "General", "verbose", cfg.verbose)

    cfg.curve = parse_curve(cp)
    if not cfg.curve:
        LOG.warning("配置里没有 [Curve] 段，智能/曲线模式将不做任何调速")

    # 旧 [Levels] 兼容：level0..levelN = 百分比
    if cp.has_section("Levels"):
        lv = []
        for k, v in cp.items("Levels", raw=True):
            v = strip_inline_comment(v)
            m = re.match(r"^(?:level)?\s*(\d+)$", k.strip().lower())
            if m and v.isdigit():
                lv.append((int(m.group(1)), int(v)))
        lv.sort()
        cfg.manual_levels = [(str(i), p) for i, p in lv]
    if not cfg.manual_levels and cfg.curve:
        cfg.manual_levels = [(str(i), p) for i, (_, _, p) in enumerate(cfg.curve)]

    return cfg


# ---------------------------------------------------------------------------
# 控制器
# ---------------------------------------------------------------------------
class Controller:
    def __init__(self, cfg: Config, dry_run: bool = False):
        self.cfg = cfg
        self.dry_run = dry_run
        self.sensors = discover_sensors()
        self.cpu_sensor = pick_cpu_sensor(self.sensors, cfg.cpu_sensor)
        self.backend = NoneBackend() if dry_run else build_backend(cfg)
        self.mode = cfg.mode
        self.manual_percent = cfg.manual_percent
        self.last_written: Optional[int] = None
        self.fallback_active = False
        self.fast_until = 0.0
        self.read_fail = 0
        self.history: list[tuple[float, float]] = []   # (monotonic, temp)
        self.last_temp: Optional[float] = None
        self.last_error = ""
        self.started = time.time()
        self._lock = threading.Lock()

        if self.cpu_sensor:
            LOG.info("CPU 温度源: %s (%s)", self.cpu_sensor.path, self.cpu_sensor.name)
        else:
            LOG.error("找不到任何温度源！")
        LOG.info("后端: %s", self.backend.describe())

    # -- 读温度 -------------------------------------------------------------
    def read_temp(self) -> Optional[float]:
        if not self.cpu_sensor:
            return None
        return self.cpu_sensor.read()

    # -- 决策 ---------------------------------------------------------------
    @staticmethod
    def _clamp_pct(v) -> int:
        return max(0, min(100, int(round(v))))

    def decide(self, temp: Optional[float], now: float) -> tuple[Optional[int], str]:
        """返回 (目标转速%，原因)。None 表示不写。"""
        cfg = self.cfg

        # 1) 温度读不到 → 兜底（若开启），否则保持不动
        if temp is None:
            self.read_fail += 1
            if self.read_fail >= cfg.sensor_fail_count:
                if cfg.fallback_enabled:
                    return self._clamp_pct(cfg.fallback_percent), "sensor-fail-fallback"
                return None, "sensor-fail"
            return None, "sensor-read-retry"

        self.read_fail = 0

        # 2) 手动模式
        if self.mode == "manual":
            return self._clamp_pct(self.manual_percent), "manual"
        if self.mode == "off":
            return None, "off"

        # 3) 曲线基础值
        base = cfg.curve_lookup(temp)
        if not cfg.curve:
            return None, "no-curve"

        # 4) 温度安全兜底（滞回），在智能模式与曲线模式下都生效
        if cfg.fallback_enabled:
            if not self.fallback_active and temp >= cfg.fallback_high_c:
                self.fallback_active = True
                LOG.warning("触发高温兜底: %.1f°C >= %.1f°C", temp, cfg.fallback_high_c)
            elif self.fallback_active and temp <= cfg.fallback_low_c:
                self.fallback_active = False
                LOG.info("解除高温兜底: %.1f°C <= %.1f°C", temp, cfg.fallback_low_c)
            if self.fallback_active:
                return self._clamp_pct(cfg.fallback_percent), "fallback"

        if self.mode == "curve":
            return self._clamp_pct(base), "curve"

        # 5) 智能安静：滑窗升温检测
        self.history.append((now, temp))
        cutoff = now - cfg.heat_window_s
        self.history = [(t, v) for t, v in self.history if t >= cutoff]
        delta = 0.0
        if len(self.history) >= 2:
            delta = self.history[-1][1] - min(v for _, v in self.history)

        if delta >= cfg.heat_threshold_c:
            if self.fast_until < now:
                LOG.info("检测到快速升温 %.1f°C/%.0fs → 进入快散 %ds",
                         delta, cfg.heat_window_s, cfg.fast_duration_s)
            self.fast_until = now + cfg.fast_duration_s

        if self.fast_until > now:
            mult, why = cfg.fast_multiplier, "fast"
        else:
            mult, why = cfg.quiet_multiplier, "quiet"

        return self._clamp_pct(base * mult), \
            f"smart-{why}(base={base},x{mult})"

    # -- 写风扇 -------------------------------------------------------------
    def apply(self, target: Optional[int], why: str) -> None:
        if target is None:
            LOG.debug("不写入（%s）", why)
            return
        target = max(0, min(100, target))
        prev = self.last_written
        if prev is not None and abs(target - prev) < self.cfg.tolerance:
            LOG.debug("变化 %.1f%% < 容差 %.1f%%，跳过写入（%s）",
                      abs(target - prev), self.cfg.tolerance, why)
            return
        if self.dry_run:
            LOG.info("[dry-run] 目标 %d%%（%s）", target, why)
            self.last_written = target
            return
        ok = self.backend.write_percent(target)
        if ok:
            self.last_written = target
            LOG.info("风扇 -> %d%%  (%s)", target, why)
        else:
            self.last_error = f"写 {target}% 失败"
            LOG.error("写入风扇 %d%% 失败（%s）", target, why)

    def set_auto(self) -> None:
        if self.dry_run:
            return
        if self.backend.set_auto():
            LOG.info("已交还 BIOS/EC 自动控制")
        self.last_written = None

    # -- 状态 ---------------------------------------------------------------
    def status(self) -> dict:
        temp = self.read_temp()
        return {
            "time": time.strftime("%F %T"),
            "uptime_s": round(time.time() - self.started),
            "mode": self.mode,
            "cpu_temp_c": temp,
            "cpu_sensor": self.cpu_sensor.path if self.cpu_sensor else None,
            "fan_percent": self.backend.read_percent(),
            "fan_rpm": self.backend.read_rpm(),
            "last_written": self.last_written,
            "fallback_active": self.fallback_active,
            "fast_active": self.fast_until > time.monotonic(),
            "config": self.cfg.path,
            "backend": self.backend.describe(),
            "last_error": self.last_error,
            "curve": [{"from": lo, "to": (None if hi == float("inf") else hi), "percent": p}
                      for lo, hi, p in self.cfg.curve],
        }

    # -- 主循环 -------------------------------------------------------------
    def run(self, stop: threading.Event) -> None:
        interval = self.cfg.interval_ms / 1000.0
        while not stop.is_set():
            try:
                now = time.monotonic()
                temp = self.read_temp()
                if temp is not None:
                    self.last_temp = temp
                target, why = self.decide(temp, now)
                self.apply(target, why)
                LOG.debug("temp=%s target=%s why=%s", temp, target, why)
            except Exception:                      # 守护进程绝不允许崩
                LOG.exception("主循环异常（已忽略，继续运行）")
            stop.wait(interval)


# ---------------------------------------------------------------------------
# 控制 socket（CLI 用）
# ---------------------------------------------------------------------------
class ControlServer(threading.Thread):
    daemon = True

    def __init__(self, path: str, ctrl: Controller, on_reload=None, on_quit=None):
        super().__init__(name="control")
        self.path = path
        self.ctrl = ctrl
        self.on_reload = on_reload
        self.on_quit = on_quit
        self.sock: Optional[socket.socket] = None

    def run(self) -> None:
        try:
            if os.path.exists(self.path):
                os.unlink(self.path)
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.bind(self.path)
            os.chmod(self.path, 0o666)
            self.sock.listen(8)
        except OSError as e:
            LOG.error("无法监听 %s: %s（CLI 控制不可用）", self.path, e)
            return
        LOG.info("控制 socket: %s", self.path)
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                try:
                    line = conn.makefile("rw", encoding="utf-8").readline().strip()
                    conn.sendall((json.dumps(self.handle(line), ensure_ascii=False) + "\n").encode())
                except Exception as e:                      # noqa: BLE001
                    try:
                        conn.sendall((json.dumps({"error": str(e)}) + "\n").encode())
                    except OSError:
                        pass

    def handle(self, line: str) -> dict:
        parts = line.split()
        if not parts:
            return {"error": "empty"}
        cmd, args = parts[0], parts[1:]
        c = self.ctrl
        if cmd == "status":
            return c.status()
        if cmd == "mode" and args:
            m = args[0].lower()
            if m not in ("off", "manual", "curve", "smart"):
                return {"error": f"未知模式 {m}"}
            c.mode = m
            c.last_written = None       # 强制下一次必写
            c.history.clear()
            LOG.info("模式切换 -> %s", m)
            return {"ok": True, "mode": m}
        if cmd == "speed" and args:
            try:
                v = int(args[0])
            except ValueError:
                return {"error": "speed 需要整数"}
            c.mode = "manual"
            c.manual_percent = max(0, min(100, v))
            c.last_written = None
            LOG.info("手动转速 -> %d%%", c.manual_percent)
            return {"ok": True, "manual_percent": c.manual_percent}
        if cmd == "level" and args:
            try:
                idx = args[0]
            except IndexError:
                return {"error": "level 需要序号"}
            levels = dict(c.cfg.manual_levels)
            if idx not in levels:
                return {"error": f"档位 {idx} 不存在", "levels": c.cfg.manual_levels}
            c.mode = "manual"
            c.manual_percent = levels[idx]
            c.last_written = None
            return {"ok": True, "level": idx, "manual_percent": c.manual_percent}
        if cmd == "levels":
            return {"levels": c.cfg.manual_levels}
        if cmd == "reload":
            if self.on_reload:
                self.on_reload()
            return {"ok": True, "reloaded": c.cfg.path}
        if cmd == "quit":
            if self.on_quit:
                self.on_quit()
            return {"ok": True, "message": "stopping"}
        return {"error": f"未知命令 {cmd}"}


def send_command(path: str, line: str) -> dict:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(5)
            s.connect(path)
            s.sendall((line + "\n").encode())
            data = b""
            while not data.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
    except OSError as e:
        return {"error": f"无法连接守护进程 {path}: {e}"}
    try:
        return json.loads(data.decode() or "{}")
    except json.JSONDecodeError:
        return {"error": f"响应解析失败: {data!r}"}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def cmd_probe(cfg: Config) -> int:
    print("== 温度源 ==")
    sensors = discover_sensors()
    for s in sensors:
        v = s.read()
        mark = "  <== 将作为 CPU 温度" if s is pick_cpu_sensor(sensors, cfg.cpu_sensor) else ""
        print(f"  {s.name:14} {s.label:16} {s.path:44} {v if v is None else round(v,1)}°C{mark}")
    print("== 后端 ==")
    be = build_backend(cfg)
    print(f"  选中: {json.dumps(be.describe(), ensure_ascii=False)}")
    if be.name == "none":
        print("  提示: 先跑 asusfan-probe.sh；本机唯一可行路径是 EC：")
        print("        sudo modprobe ec_sys write_support=1")
        print("        sudo python3 ecfan.py read")
    wmi_root = DebugfsWmiBackend._find_root()
    if os.path.isdir(wmi_root):
        print(f"  WMI debugfs 节点 {wmi_root}: {' '.join(sorted(os.listdir(wmi_root)))}")
    else:
        print(f"  WMI debugfs {wmi_root} 不存在（mount -t debugfs none /sys/kernel/debug）")
    print(f"  EC 接口 {cfg.ec_io_path}: "
          f"{'存在' if os.path.exists(cfg.ec_io_path) else '不存在（modprobe ec_sys write_support=1）'}")
    if os.path.exists(cfg.ec_io_path):
        try:
            with open(cfg.ec_io_path, "rb", buffering=0) as f:
                f.seek(0x61)
                qfan = f.read(1)[0]
                f.seek(0xBD)
                osdt = f.read(1)[0]
            print(f"  EC QFAN(0x61)=0x{qfan:02x}  OSDT(0xBD)=0x{osdt:02x}"
                  f"{'  (OSDT!=1，ECD2 可能不生效)' if osdt != 1 else ''}")
        except OSError as e:
            print(f"  EC 读取失败: {e}（需要 root）")
    print("== 曲线 ==")
    for lo, hi, pct in cfg.curve:
        print(f"  {lo:>6.0f} ~ {'inf' if hi == float('inf') else f'{hi:.0f}':>6} °C -> {pct}%")
    print("== 手动档位 ==")
    print("  " + ", ".join(f"{i}:{p}%" for i, p in cfg.manual_levels) or "  (无)")
    return 0


def cmd_once(cfg: Config, dry_run: bool) -> int:
    ctrl = Controller(cfg, dry_run=dry_run)
    now = time.monotonic()
    temp = ctrl.read_temp()
    target, why = ctrl.decide(temp, now)
    auto_safe = not ctrl.backend.writable
    print(json.dumps({
        "temp_c": temp, "target_percent": target, "reason": why,
        "backend": ctrl.backend.describe(),
        "curve": [{"from": lo, "to": hi, "percent": p} for lo, hi, p in cfg.curve],
    }, ensure_ascii=False, indent=2))
    if dry_run or auto_safe:
        if auto_safe and not dry_run:
            print("(后端不可写，未碰硬件)")
        else:
            print("(dry-run: 未写硬件)")
    else:
        ctrl.apply(target, why)
        ctrl.set_auto()
    return 0


def cmd_daemon(cfg: Config, dry_run: bool, foreground: bool) -> int:
    ctrl = Controller(cfg, dry_run=dry_run)
    stop = threading.Event()
    reload_flag = threading.Event()

    def handle_signal(signum, _frame):
        LOG.info("收到信号 %s，准备退出并交还自动控制", signum)
        stop.set()

    def do_reload():
        try:
            ctrl.cfg.reload()
            ctrl.mode = ctrl.cfg.mode
            ctrl.history.clear()
            ctrl.last_written = None
            LOG.info("配置已重载: %s", ctrl.cfg.path)
        except Exception:                       # noqa: BLE001
            LOG.exception("重载配置失败，继续使用旧配置")

    def handle_hup(_signum, _frame):
        do_reload()
        reload_flag.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGHUP, handle_hup)

    ControlServer(cfg.socket_path, ctrl, on_reload=do_reload, on_quit=stop.set).start()
    LOG.info("启动完成: 模式=%s 间隔=%dms 容差=%.1f%% 曲线档位=%d",
             ctrl.mode, cfg.interval_ms, cfg.tolerance, len(cfg.curve))
    try:
        ctrl.run(stop)
    finally:
        ctrl.set_auto()
        try:
            if os.path.exists(cfg.socket_path):
                os.unlink(cfg.socket_path)
        except OSError:
            pass
        LOG.info("已退出")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="华硕笔记本风扇控制守护进程")
    ap.add_argument("-c", "--config", default=DEFAULT_CONFIG, help="配置文件路径")
    ap.add_argument("--socket", default=None, help="覆盖控制 socket 路径")
    ap.add_argument("--dry-run", action="store_true", help="只计算不写硬件")
    ap.add_argument("-v", "--verbose", action="store_true", help="调试日志")
    sub = ap.add_subparsers(dest="cmd")

    p_d = sub.add_parser("daemon", help="常驻运行（systemd 用）")
    p_d.add_argument("-F", "--foreground", action="store_true", help="不 fork（systemd 默认即可）")

    sub.add_parser("probe", help="打印探测结果")
    p_o = sub.add_parser("once", help="单次决策（调试）")
    p_o.add_argument("--dry-run", action="store_true", help="只计算不写硬件")
    sub.add_parser("status", help="查询运行中的守护进程")
    sub.add_parser("levels", help="列出档位")
    p_m = sub.add_parser("mode", help="切换模式")
    p_m.add_argument("mode", choices=["off", "manual", "curve", "smart"])
    p_s = sub.add_parser("speed", help="手动转速百分比")
    p_s.add_argument("percent", type=int)
    p_l = sub.add_parser("level", help="手动档位")
    p_l.add_argument("index")
    sub.add_parser("reload", help="让守护进程重载配置")
    sub.add_parser("quit", help="停止守护进程")

    args = ap.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if (args.verbose or os.environ.get("ASUSFANCTL_DEBUG")) else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%F %T",
    )

    cfg = load_config(args.config)
    if args.verbose:
        cfg.verbose = True
    if args.socket:
        cfg.socket_path = args.socket

    cmd = args.cmd or "status"
    dry_run = bool(args.dry_run or getattr(args, "dry_run", False))
    if cmd == "daemon":
        return cmd_daemon(cfg, dry_run, True)
    if cmd == "probe":
        return cmd_probe(cfg)
    if cmd == "once":
        return cmd_once(cfg, dry_run)
    if cmd in ("status", "mode", "speed", "level", "levels", "reload", "quit"):
        line = cmd if cmd in ("status", "levels", "reload", "quit") else \
            (f"{cmd} {getattr(args, 'mode', None) or getattr(args, 'percent', None) or getattr(args, 'index', '')}")
        res = send_command(cfg.socket_path, line)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if "error" not in res else 1
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
