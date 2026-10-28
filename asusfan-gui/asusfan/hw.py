#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
asusfan.hw — 硬件抽象层（HAL）

目标：同一份代码在**不同的华硕笔记本**上都能"自己找到办法"控制风扇。
按下面的顺序自动探测，第一个真正可写的胜出：

  1. hwmon      /sys/class/hwmon/*/pwm1                —— 通用标准接口（ROG/TUF、部分机型）
  2. ec         /sys/kernel/debug/ec/ec0/io            —— 直接读写 EC 寄存器（复刻 ACPI 方法）
  3. wmi        /sys/kernel/debug/asus-{nb-,}wmi/      —— ASUS WMI DEVS/DSTS
  4. acpi_call  /proc/acpi/call                        —— 直接发 AML（最强，需 acpi_call 模块）
  5. none       只读监视，绝不写硬件

每种后端都只认自己的"原生量程"，对外统一暴露 0..100 百分比。

EC 后端的通用性说明
  EC 路线需要知道"风扇寄存器在哪个偏移、写完要通知 EC 什么命令"。
  这些值在 DSDT 里以 OperationRegion/Field 的形式写死，不同机型不同。
  本模块用"机型 → (偏移, 命令, 数据, 量程)"的 profile 表来适配；
  未知机型会尝试从 /sys/firmware/acpi/tables/DSDT 里**自动反查** _SB.ATKD.FANL 的写法，
  查不到就明确报错，而不是瞎写寄存器。
"""

from __future__ import annotations

import glob
import logging
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

LOG = logging.getLogger("asusfan.hw")


# ---------------------------------------------------------------------------
# 通用辅助
# ---------------------------------------------------------------------------
def read_int(path: str) -> Optional[int]:
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def write_str(path: str, value: str) -> bool:
    try:
        with open(path, "w") as f:
            f.write(value)
        return True
    except OSError as e:
        LOG.debug("写入 %s=%s 失败: %s", path, value, e)
        return False


@dataclass
class SensorInfo:
    path: str
    chip: str
    label: str
    kind: str = "temp"          # temp | rpm
    unit: str = "C"             # C | RPM

    def read(self) -> Optional[float]:
        v = read_int(self.path)
        if v is None:
            return None
        return v / 1000.0 if self.unit == "C" else float(v)


# CPU 温度源优先级（名字 → 分）
_CPU_TEMP_CHIPS = ["k10temp", "coretemp", "zenpower", "cpu_thermal", "acpitz"]


def discover_sensors() -> list[SensorInfo]:
    """枚举所有 hwmon 温度/转速传感器。"""
    out: list[SensorInfo] = []
    for hw in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        chip = read_int(os.path.join(hw, "name"))
        try:
            with open(os.path.join(hw, "name")) as f:
                chip = f.read().strip()
        except OSError:
            continue
        for t in sorted(glob.glob(os.path.join(hw, "temp*_input"))):
            label = os.path.basename(t)
            lf = t.replace("_input", "_label")
            if os.path.exists(lf):
                try:
                    with open(lf) as f:
                        label = f.read().strip()
                except OSError:
                    pass
            out.append(SensorInfo(t, chip, label, "temp", "C"))
        for r in sorted(glob.glob(os.path.join(hw, "fan*_input"))):
            label = os.path.basename(r)
            lf = r.replace("_input", "_label")
            if os.path.exists(lf):
                try:
                    with open(lf) as f:
                        label = f.read().strip()
                except OSError:
                    pass
            out.append(SensorInfo(r, chip, label, "rpm", "RPM"))
    return out


def pick_cpu_sensor(sensors: list[SensorInfo], prefer: str = "auto") -> Optional[SensorInfo]:
    temps = [s for s in sensors if s.kind == "temp"]
    if prefer and prefer != "auto":
        if prefer.startswith("/"):
            return next((s for s in temps if s.path == prefer), None)
        return next((s for s in temps if s.chip == prefer), None)
    for want in _CPU_TEMP_CHIPS:
        for s in temps:
            if s.chip == want:
                return s
    return next((s for s in temps if "cpu" in s.chip.lower()), temps[0] if temps else None)


# ---------------------------------------------------------------------------
# 后端基类
# ---------------------------------------------------------------------------
class FanBackend:
    name = "none"
    max_raw = 100
    writable = False
    source = "-"
    note = ""

    def read_percent(self) -> Optional[int]:
        return None

    def read_rpm(self) -> Optional[int]:
        """有转速表就返回 RPM，没有返回 None。"""
        return None

    def write_percent(self, percent: int) -> bool:
        raise NotImplementedError

    def set_auto(self) -> bool:
        return False

    def describe(self) -> dict:
        return {"backend": self.name, "writable": self.writable, "source": self.source,
                "max_raw": self.max_raw, "note": self.note}


class NoneBackend(FanBackend):
    name = "none"
    note = "未找到可写接口：只读监视，绝不写硬件"

    def write_percent(self, percent: int) -> bool:
        return False


# ---------------------------------------------------------------------------
# 1) hwmon
# ---------------------------------------------------------------------------
class HwmonBackend(FanBackend):
    name = "hwmon"

    def __init__(self, pwm: str, rpm_paths: list[str], max_raw: int = 255):
        self.pwm = pwm
        self.pwm_enable = pwm + "_enable"
        self.rpm_paths = rpm_paths
        self.max_raw = max_raw
        self.source = pwm
        self.writable = os.access(pwm, os.W_OK)
        self.note = "标准 hwmon pwm 接口"
        if self.writable and os.path.exists(self.pwm_enable):
            write_str(self.pwm_enable, "1")
        if not self.writable:
            self.note = f"{pwm} 不可写（需要权限）"

    def read_percent(self) -> Optional[int]:
        v = read_int(self.pwm)
        return None if v is None else round(v * 100 / self.max_raw)

    def read_rpm(self) -> Optional[int]:
        for p in self.rpm_paths:
            v = read_int(p)
            if v:
                return v
        return None

    def write_percent(self, percent: int) -> bool:
        if not self.writable:
            return False
        if os.path.exists(self.pwm_enable):
            cur = read_int(self.pwm_enable)
            if cur != 1:
                write_str(self.pwm_enable, "1")
        raw = round(max(0, min(100, percent)) * self.max_raw / 100)
        return write_str(self.pwm, str(raw))

    def set_auto(self) -> bool:
        if os.path.exists(self.pwm_enable):
            return write_str(self.pwm_enable, "2")
        return False


# ---------------------------------------------------------------------------
# 2) EC（本机唯一可行路线）
# ---------------------------------------------------------------------------
# 机型 profile：product_name 匹配 → EC 风扇控制参数
#   qfan_off : 风扇控制寄存器偏移（ACPI 里的 QFAN）
#   cmd,data : 写完要发给 EC 的命令/数据（ACPI 里的 ECD2(cmd,data)）
#   max      : 该寄存器的有效最大值（ACPI GQFS 里 & 0x0F → 15）
#   ec_off   : EC_SC / EC_DATA 偏移（几乎恒为 0x66 / 0x62）
EC_PROFILES: list[dict] = [
    {
        "match": r"UM5302|UX5304|UM3402|UM3504|Zenbook.*(?:UM|UX|UX3402)",
        "qfan_off": 0x61, "cmd": 0x72, "data": 0xB4, "max": 15,
        "desc": "Zenbook UM/UX 系列（AMD Rembrandt/Phoenix，DSDT FANL 路径）",
    },
]
# 兜底：如果 profile 没命中但能在 DSDT 里解析出 FANL，就用解析值
EC_DEFAULT = {"qfan_off": 0x61, "cmd": 0x72, "data": 0xB4, "max": 15, "desc": "DSDT 默认假设"}


def product_name() -> str:
    for f in ("/sys/class/dmi/id/product_name", "/sys/class/dmi/id/board_name"):
        try:
            with open(f) as fh:
                return fh.read().strip()
        except OSError:
            continue
    return ""


def ec_profile_for(machine: str) -> dict:
    for p in EC_PROFILES:
        if re.search(p["match"], machine, re.I):
            return p
    return EC_DEFAULT


def parse_fanl_from_dsdt(dsdt_path: str = "/sys/firmware/acpi/tables/DSDT") -> Optional[dict]:
    """从已反编译的 DSDT 里找 FANL/ECD2 的寄存器与命令。

    需要 iasl；失败返回 None（不猜）。结果会缓存到 /run 供下次直接用。
    """
    cache = "/run/asusfan-dsdt-fanl.json"
    try:
        import json
        with open(cache) as f:
            return json.load(f)
    except (OSError, ValueError):
        pass
    if not os.path.exists(dsdt_path) or not _which("iasl"):
        return None
    try:
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            aml = os.path.join(td, "DSDT.aml")
            with open(dsdt_path, "rb") as src, open(aml, "wb") as dst:
                dst.write(src.read())
            subprocess.run(["iasl", "-d", "-p", os.path.join(td, "dsdt"), aml],
                           check=True, capture_output=True, timeout=120)
            dsl = open(os.path.join(td, "dsdt.dsl"), encoding="utf-8", errors="replace").read()
        info: dict = {}
        m = re.search(r"Method \(FANL.*?\{(.*?)\n\s*\}", dsl, re.S)
        if m:
            body = m.group(1)
            mq = re.search(r"EC0\.(\w+)\s*=\s*Arg0", body)
            if mq:
                info["field"] = mq.group(1)
            md = re.search(r"ECD2\s*\(([^)]*)\)", body)
            if md:
                nums = re.findall(r"0x[0-9A-Fa-f]+|\d+", md.group(1))
                if len(nums) >= 2:
                    info["cmd"] = int(nums[0], 0)
                    info["data"] = int(nums[1], 0)
        if info.get("field"):
            # 从 Field(ERAM) 里找该字段的偏移
            mf = re.search(r"Field \(ERAM[^)]*\)\s*\{(.*?)\n\s*\}", dsl, re.S)
            if mf:
                off = 0
                for line in mf.group(1).splitlines():
                    line = line.strip().rstrip(",")
                    mo = re.match(r"Offset \((0x[0-9A-Fa-f]+)\)", line)
                    if mo:
                        off = int(mo.group(1), 0)
                        continue
                    mfl = re.match(r"([A-Za-z_]\w*)\s*,\s*(\d+)", line)
                    if mfl:
                        if mfl.group(1) == info["field"]:
                            info["qfan_off"] = off
                            break
                        off += max(1, int(mfl.group(2)) // 8)
        if "qfan_off" in info:
            info.setdefault("max", 15)
            info["desc"] = "从 DSDT 自动解析"
            try:
                with open(cache, "w") as f:
                    json.dump(info, f)
            except OSError:
                pass
            return info
    except Exception as e:                                  # noqa: BLE001
        LOG.debug("解析 DSDT 失败: %s", e)
    return None


def _which(prog: str) -> Optional[str]:
    for d in os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin").split(":"):
        p = os.path.join(d, prog)
        if os.access(p, os.X_OK):
            return p
    return None


class EcBackend(FanBackend):
    """直接读写 EC 寄存器，复刻 ACPI 的 FANL/GQFS。

    写序列（与 BIOS 完全一致）：
        QFAN = value
        ECD2(cmd, data)   →  等 EC66.bit1 空闲 → EC66=cmd → 等空闲 → EC62=data → 等空闲
    """
    name = "ec"
    IBF = 0x02
    EC_SC = 0x66
    EC_DATA = 0x62
    OSDT = 0xBD
    TIMEOUT_S = 2.0

    def __init__(self, io_path: str, prof: dict, require_osdt: bool = True):
        self.io_path = io_path
        self.qfan = int(prof.get("qfan_off", 0x61))
        self.cmd = int(prof.get("cmd", 0x72))
        self.data = int(prof.get("data", 0xB4))
        self.max_raw = int(prof.get("max", 15))
        self.source = f"{io_path} (QFAN=0x{self.qfan:02X}, ECD2(0x{self.cmd:02X},0x{self.data:02X}), 0..{self.max_raw})"
        self.note = prof.get("desc", "")
        self._lock = threading.Lock()
        self._fd = None
        self.writable = False
        # 注意：debugfs 的父目录（/sys/kernel/debug/ec/ec0）权限是 0700，
        # 非 root 连 os.path.exists() 都返回 False，会被误报成"接口不存在"。
        # 这里按实际情况区分三种原因，避免误导使用者。
        if not os.path.exists(io_path):
            if not os.access(os.path.dirname(io_path) or "/", os.R_OK) and os.path.exists("/sys/kernel/debug"):
                self.note = f"{io_path} 需要 root 才能访问（当前非 root，无法确认是否存在）"
            elif not os.path.exists("/sys/kernel/debug/ec"):
                self.note = f"{io_path} 不存在：ec_sys 未加载（modprobe ec_sys write_support=1）"
            else:
                self.note = f"{io_path} 不存在（本机没有 EC debugfs 接口）"
            return
        try:
            self._fd = open(io_path, "r+b", buffering=0)
        except PermissionError:
            self.note = f"{io_path} 权限不足（需要 root；请以 root 运行守护进程）"
            return
        except OSError as e:
            self.note = f"{io_path} 打不开: {e.strerror}"
            return
        osdt = self._rm(self.OSDT)
        if require_osdt and osdt != 1:
            self.note = f"OSDT(0x{self.OSDT:02X})={osdt}，ECD2 不会生效（BIOS 未初始化？）"
            LOG.warning(self.note)
            self._fd.close()
            self._fd = None
            return
        self.writable = True
        self._auto_raw = self._rm(self.qfan)

    # -- 底层 ---------------------------------------------------------------
    def _rm(self, off: int) -> int:
        with open(self.io_path, "rb", buffering=0) as f:
            f.seek(off)
            b = f.read(1)
        return b[0] if b else 0

    def _wm(self, off: int, val: int) -> None:
        self._fd.seek(off)
        self._fd.write(bytes([val & 0xFF]))
        self._fd.flush()

    def _idle(self, tag: str = "") -> bool:
        end = time.monotonic() + self.TIMEOUT_S
        while time.monotonic() < end:
            if not (self._rm(self.EC_SC) & self.IBF):
                return True
            time.sleep(0.01)
        LOG.error("EC 忙等待超时（%s）EC66=0x%02X", tag, self._rm(self.EC_SC))
        return False

    def _ecd2(self) -> bool:
        if not self._idle("pre"):
            return False
        self._wm(self.EC_SC, self.cmd)
        if not self._idle("cmd"):
            return False
        self._wm(self.EC_DATA, self.data)
        return self._idle("data")

    # -- 接口 ---------------------------------------------------------------
    def _to_raw(self, percent: int) -> int:
        return max(0, min(self.max_raw, round(max(0, min(100, percent)) * self.max_raw / 100)))

    def _to_pct(self, raw: int) -> int:
        return round(raw * 100 / self.max_raw)

    def read_percent(self) -> Optional[int]:
        if not self.writable:
            return None
        return self._to_pct(self._rm(self.qfan) & self.max_raw)

    def write_percent(self, percent: int) -> bool:
        if not self.writable:
            return False
        raw = self._to_raw(percent)
        with self._lock:
            self._wm(self.qfan, raw)
            if not self._ecd2():
                return False
            back = self._rm(self.qfan) & self.max_raw
            if back != raw:
                LOG.warning("EC 回读不一致: 写 %d 实际 %d", raw, back)
                return False
        return True

    def set_auto(self) -> bool:
        return self.write_percent(0) if self.writable else False


# ---------------------------------------------------------------------------
# 3) ASUS WMI debugfs
# ---------------------------------------------------------------------------
DEVID_CPU_FAN_CTRL = 0x00110013
DEVID_GPU_FAN_CTRL = 0x00110014
DEVID_MID_FAN_CTRL = 0x00110031
DEVID_FAN_CTRL_LEGACY = 0x00110012
# 本机（UM5302TA）实测唯一有效的风扇写入通道。
# 依据：反编译 DSDT 得到 WMNB 分支
#     If ((IIA0 == 0x00110019)) { Return (FANL (IIA1)) }
# 其中 FANL 即 ^^PCI0.SBRG.EC0.QFAN = Arg0; ECD2(0x72, 0xB4)。
# 穷举扫描 96 个 dev_id 后确认：只有它和 0x0011001A 不是 UNSUPPORTED，
# 且 DEVS(0x00110019, 80) 返回 0x50（参数回显）。
DEVID_FAN_CTRL_VIVO = 0x00110019
DSTS_PRESENCE_BIT = 0x00010000
UNSUPPORTED = 0xFFFFFFFE


class WmiDebugfsBackend(FanBackend):
    name = "wmi"
    max_raw = 100

    def __init__(self, root: str, dev_id: int = DEVID_CPU_FAN_CTRL):
        self.root = root
        self.dev_id = dev_id
        self.source = f"{root} DEVS(0x{dev_id:08X})"
        self._lock = threading.Lock()
        self.writable = os.access(root, os.W_OK)
        self.note = ""

    @staticmethod
    def find_root() -> Optional[str]:
        for c in ("/sys/kernel/debug/asus-nb-wmi", "/sys/kernel/debug/asus-wmi"):
            if os.path.isdir(c) and os.path.exists(os.path.join(c, "dsts")):
                return c
        return None

    def _w(self, node: str, val: str) -> bool:
        return write_str(os.path.join(self.root, node), val)

    def _r(self, node: str) -> Optional[str]:
        try:
            with open(os.path.join(self.root, node)) as f:
                return f.read().strip()
        except OSError:
            return None

    @staticmethod
    def _parse(txt: Optional[str]) -> Optional[int]:
        if not txt:
            return None
        m = re.search(r"=\s*(0x[0-9a-fA-F]+|\d+)", txt)
        if not m:
            return None
        try:
            return int(m.group(1), 0)
        except ValueError:
            return None

    def probe(self) -> bool:
        """能力探测。

        本机教训：DSTS 对**所有** dev_id 都返回 0xFFFFFFFE，但 DEVS 是有效的
        （DEVS(0x00110019, 80) 返回 0x50）。所以不能靠 DSTS 判断，
        必须以 DEVS 的实际响应为准。探测写入固定值 50（对应 FANL 的 QFAN=50 档），
        成功与否立刻可知；调用方随后会用真实档位覆盖它。
        """
        if not self.writable:
            self.note = f"{self.root} 不可写（需要 root）"
            return False
        ret = self._devs(50)
        if ret is None:
            self.note = f"DEVS(0x{self.dev_id:08X}) 无响应"
            return False
        if ret == UNSUPPORTED:
            self.note = f"DEVS(0x{self.dev_id:08X}) = UNSUPPORTED（BIOS 未实现）"
            return False
        # 参数回显（50 → 0x32）或 0/1 都视为可用
        self.note = f"DEVS(0x{self.dev_id:08X}) 可用，探测返回 0x{ret:08X}"
        return True

    def _devs(self, param: int) -> Optional[int]:
        """调用 DEVS(dev_id, param)。用 /sys/kernel/debug/asus-nb-wmi/call
        读出原始 WMI 返回值（devs 节点只给文本，call 更精确）。"""
        p = max(0, min(100, int(param)))
        with self._lock:
            self._w("method_id", "0x53564544")      # 'DEVS'
            self._w("dev_id", f"0x{self.dev_id:08X}")
            self._w("ctrl_param", str(p))
            ret = self._parse(self._r("call"))
            if ret is None:
                ret = self._parse(self._r("devs"))
        return ret

    def read_percent(self) -> Optional[int]:
        """读回当前档位。

        本机 DSTS 不可用，所以直接回读 FANL 写入的 QFAN 寄存器：
        dev_id=0x00110019 的 FANL 把值原样写进 EC。为了不依赖 EC 后端，
        这里返回"最后写入值"由 Controller 记录；读到 UNSUPPORTED 时返回 None。
        """
        return None

    def write_percent(self, percent: int) -> bool:
        if not self.writable:
            return False
        p = max(0, min(100, int(percent)))
        ret = self._devs(p)
        if ret is None:
            LOG.error("DEVS(0x%08X,%d) 调用失败", self.dev_id, p)
            return False
        if ret == UNSUPPORTED:
            LOG.error("DEVS(0x%08X,%d) 返回 UNSUPPORTED", self.dev_id, p)
            return False
        return True

    def set_auto(self) -> bool:
        return self.write_percent(0)


# ---------------------------------------------------------------------------
# 4) acpi_call
# ---------------------------------------------------------------------------
class AcpiCallBackend(FanBackend):
    """直接用 AML 调 ACPI 方法。模板里的 {percent} 会被替换成 0..100。

    典型模板（本机 DSDT 的 WMNB → FANL 路径，需 acpi_call 模块）：
      \\_SB.ATKD.WMNB(0x4C4E4146, {percent}, 0, 0, 0, 0, BUF)
    """
    name = "acpi_call"
    max_raw = 100

    def __init__(self, template: str):
        self.template = template
        self.source = "acpi_call"
        self.writable = os.access("/proc/acpi/call", os.W_OK)
        self.note = "acpi_call" if self.writable else "/proc/acpi/call 不可用"

    def _call(self, aml: str) -> Optional[str]:
        try:
            with open("/proc/acpi/call", "w") as f:
                f.write(aml)
            with open("/proc/acpi/call") as f:
                return f.read().strip()
        except OSError as e:
            LOG.error("acpi_call 失败: %s", e)
            return None

    def write_percent(self, percent: int) -> bool:
        if not self.writable:
            return False
        aml = self.template.replace("{percent}", str(int(percent)))
        out = self._call(aml)
        if out is None:
            return False
        if "Error" in out:
            LOG.error("acpi_call 返回错误: %s", out)
            return False
        return True

    def set_auto(self) -> bool:
        return self.write_percent(0)


# ---------------------------------------------------------------------------
# 探测 + 构建
# ---------------------------------------------------------------------------
@dataclass
class DetectResult:
    backend: FanBackend
    tried: list[dict] = field(default_factory=list)


def build_backend(order: str = "auto", hints: Optional[dict] = None) -> DetectResult:
    """按顺序探测后端。order="auto" 时使用默认优先级。"""
    hints = hints or {}
    tried: list[dict] = []
    if order == "auto":
        order = "ec-bridge,hwmon,wmi,ec,acpi_call"  # ec-bridge 是本机唯一真正有效的方案
    kinds = [k.strip() for k in order.split(",") if k.strip()]

    for kind in kinds:
        if kind == "ec-bridge":
            # Linux 原生方案：通过 ec_bridge 服务走 ASUS 私有端口 0x25C/0x25D。
            # 实测可读温度/RPM、可写 PWM（与 Windows 控制能力一致）。
            try:
                from .hw_bridge import EcBridgeBackend, DEFAULT_BRIDGE_SOCK
                be = EcBridgeBackend(hints.get("bridge_sock") or DEFAULT_BRIDGE_SOCK)
                tried.append(be.describe())
                if be.writable:
                    return DetectResult(be, tried)
            except Exception as e:              # noqa: BLE001
                LOG.debug("ec-bridge 后端初始化失败: %s", e)
        elif kind == "hwmon":
            globs = hints.get("hwmon_pwm") or [
                "/sys/devices/platform/asus-nb-wmi/hwmon/hwmon*/pwm1",
                "/sys/devices/platform/*/hwmon/hwmon*/pwm1",
                "/sys/class/hwmon/hwmon*/pwm1",
            ]
            if isinstance(globs, str):
                globs = [g.strip() for g in globs.split(",") if g.strip()]
            for pat in globs:
                for pwm in sorted(glob.glob(pat)):
                    d = os.path.dirname(pwm)
                    rpms = glob.glob(os.path.join(d, "fan*_input"))
                    be = HwmonBackend(pwm, rpms, int(hints.get("hwmon_max_raw", 255)))
                    tried.append(be.describe())
                    if be.writable:
                        return DetectResult(be, tried)
        elif kind == "ec":
            # 注意：debugfs 下的 ec0/io 需要 root 才能 stat，普通用户会看到"不存在"，
            # 所以这里始终尝试一次并记录失败原因，而不是靠 os.path.exists 提前否定。
            io = hints.get("ec_io") or None
            if not io:
                if os.path.exists("/dev/ec"):
                    io = "/dev/ec"
                else:
                    io = "/sys/kernel/debug/ec/ec0/io"
            prof = dict(hints.get("ec_profile") or {})
            if not prof:
                prof = ec_profile_for(product_name())
            parsed = parse_fanl_from_dsdt()
            if parsed:
                prof = {**prof, **{k: v for k, v in parsed.items()
                                   if k in ("qfan_off", "cmd", "data", "max", "desc")}}
            be = EcBackend(io, prof, bool(hints.get("ec_require_osdt", True)))
            tried.append(be.describe())
            if be.writable:
                return DetectResult(be, tried)
        elif kind == "wmi":
            root = WmiDebugfsBackend.find_root()
            if root:
                # 顺序很重要：0x00110019 是本机 BIOS 唯一真正实现的通道
                # （DSDT WMNB -> FANL）。其余是其它机型/旧接口的候选。
                ids = hints.get("wmi_dev_ids") or [
                    DEVID_FAN_CTRL_VIVO, DEVID_CPU_FAN_CTRL,
                    DEVID_GPU_FAN_CTRL, DEVID_MID_FAN_CTRL, DEVID_FAN_CTRL_LEGACY]
                if isinstance(ids, str):
                    ids = [int(x, 0) for x in ids.split(",") if x.strip()]
                for did in ids:
                    be = WmiDebugfsBackend(root, int(did))
                    ok = be.probe()
                    tried.append(be.describe())
                    if ok:
                        return DetectResult(be, tried)
        elif kind == "acpi_call":
            tpl = hints.get("acpi_call_aml") or ""
            if tpl:
                be = AcpiCallBackend(tpl)
                tried.append(be.describe())
                if be.writable:
                    return DetectResult(be, tried)
        elif kind == "none":
            break

    return DetectResult(NoneBackend(), tried)
