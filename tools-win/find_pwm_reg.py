# -*- coding: utf-8 -*-
"""
find_pwm_reg.py — 自动找出风扇 PWM 的 EC 寄存器地址（Windows 侧）

原理
    已知 AsusWinIO64.dll 的 HealthyTable_SetFanPwmDuty(v) 能真正改变转速
    （v=0 → 0 RPM，v=120 → ~2150 RPM，v=255 → ~3500 RPM）。
    但 Linux 上没有这个 DLL，必须直接写 EC。
    所以只要找出"v 变化时 EC 里哪个地址跟着变"，就能在 Linux 上用 ec_sys 复现。

做法
    1. 确认真实自动模式基线（先不做任何写入）
    2. 在 testmode=0 下依次写 PWM = 0/60/120/180/255
    3. 每档稳定后记录 RPM + 全表读 EC 0x00-0xFF
    4. 输出只随 PWM 单调变化的地址

依赖
    AsusWinIO64.dll（与 AsusFanControl.exe 同目录）
    管理员权限（WinIO 装驱动需要）

用法（管理员 CMD / PowerShell）
    cd E:\\AsusFanControl
    python find_pwm_reg.py
"""

import ctypes
import os
import re
import subprocess
import sys
import threading
import time

EXE = r"E:\AsusFanControl\AsusFanControl.exe"
DLL = "AsusWinIO64.dll"
DEV = "\\\\.\\AsusSAIO"
IOCTL = 0x80102070
GENERIC_READ, GENERIC_WRITE = 0x80000000, 0x40000000
OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL = 3, 0x80
PWM_POINTS = [0, 60, 120, 180, 255]
SETTLE_S = 12.0          # 每档稳定时间
OUT = "ec_pwm_map.txt"

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.CreateFileW.restype = ctypes.c_void_p
k32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
k32.DeviceIoControl.restype = ctypes.c_int
k32.DeviceIoControl.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
                                ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
                                ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
k32.CloseHandle.argtypes = [ctypes.c_void_p]

_log_fh = None


def log(msg):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    if _log_fh:
        _log_fh.write(line + "\n")
        _log_fh.flush()


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def open_dev():
    h = k32.CreateFileW(DEV, GENERIC_READ | GENERIC_WRITE, 0, None,
                        OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, None)
    return None if h in (None, ctypes.c_void_p(-1).value) else h


def read_ec(h, addr, timeout=2.5):
    """带超时的单地址 EC 读取；超时返回 None（避免卡死整个 dump）。"""
    box = {}

    def work():
        buf = (ctypes.c_ubyte * 16)()
        buf[0], buf[1], buf[2] = 0xBB, 1, addr & 0xFF
        buf[10] = buf[11] = buf[12] = 1
        out = (ctypes.c_ubyte * 16)()
        got = ctypes.c_uint32(0)
        try:
            ok = k32.DeviceIoControl(h, IOCTL, buf, 16, out, 16, ctypes.byref(got), None)
            box["v"] = bytes(out)[11] if ok else None
        except Exception:                       # noqa: BLE001
            box["v"] = None

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(timeout)
    return box.get("v")


def dump_all(h, tag=""):
    """全表 0x00-0xFF，分批 + 重试。"""
    table = {}
    fails = []
    for batch in range(4):
        lo = batch * 0x40
        for a in range(lo, lo + 0x40):
            v = read_ec(h, a)
            if v is None:
                time.sleep(0.3)
                v = read_ec(h, a)               # 重试一次
            if v is None:
                fails.append(a)
            table[a] = v
            time.sleep(0.12)
        time.sleep(0.8)
        log(f"      dump {tag} 批次 {batch+1}/4 完成"
            f"（累计失败 {len(fails)}）")
    return table, fails


def exe(*args, timeout=60):
    try:
        r = subprocess.run([EXE] + list(args), cwd=os.path.dirname(EXE),
                           capture_output=True, timeout=timeout)
        return (r.stdout or b"").decode("utf-8", "replace").strip()
    except Exception as e:                      # noqa: BLE001
        return f"(失败 {e})"


def read_rpm():
    out = exe("--get-fan-speed=0")
    m = re.search(r"(-?\d+)\s*RPM", out)
    return int(m.group(1)) if m else None


def read_temp():
    out = exe("--get-cpu-temp")
    m = re.search(r"(\d+)", out)
    return int(m.group(1)) if m else None


def load_dll():
    here = os.path.dirname(os.path.abspath(__file__))
    p = os.path.join(here, DLL)
    if not os.path.exists(p):
        p = DLL
    for conv in (ctypes.WinDLL, ctypes.CDLL):
        try:
            return conv(p)
        except OSError:
            continue
    return None


def call(fn, *args):
    try:
        return True, fn(*args)
    except Exception as e:                      # noqa: BLE001
        return False, str(e)


# ---------------------------------------------------------------------------
def main() -> int:
    global _log_fh
    _log_fh = open(OUT, "w", encoding="utf-8")

    log("=" * 74)
    log("风扇 PWM 寄存器定位（Windows 侧）")
    log("=" * 74)

    dll = load_dll()
    if dll is None:
        log(f"找不到 {DLL}，请把脚本放到 AsusFanControl.exe 同目录")
        return 1

    ok, r = call(dll.InitializeWinIo)
    if not ok:
        log(f"InitializeWinIo() 失败: {r}")
        log("请用【管理员身份】的终端重跑")
        return 1
    log(f"InitializeWinIo() = {r}")

    h = open_dev()
    if h is None:
        log(f"打开 {DEV} 失败（需要管理员权限）")
        return 1
    log(f"打开 {DEV} 成功")

    try:
        # ---- 0. 真实基线：不写任何东西，静默 60 秒 ----
        log("\n[0] 真实自动模式基线（静默 60 秒，不写任何寄存器）")
        base = []
        for i in range(6):
            rpm, t = read_rpm(), read_temp()
            base.append(rpm)
            log(f"    t={i*10:3d}s  RPM={rpm}  temp={t}")
            time.sleep(10)
        log(f"    基线 RPM 序列: {base}")
        log("    ↑ 如果这里 RPM 就很高（比如 3000+），说明之前 test mode 没干净退出，"
            "请重启 Windows 后重跑本脚本")

        # ---- 1. 确认 DLL 状态 ----
        log("\n[1] DLL 状态自检")
        for nm, args in (("FanCounts", ()), ("GetFanTestMode", ())):
            ok, r = call(getattr(dll, "HealthyTable_" + nm), *args)
            log(f"    HealthyTable_{nm}() = {r if ok else 'FAIL ' + str(r)}")
        ok, r = call(dll.HealthyTable_SetFanIndex, 0)
        log(f"    HealthyTable_SetFanIndex(0) = {r if ok else 'FAIL'}")
        ok, r = call(dll.HealthyTable_SetFanTestMode, 0)
        log(f"    HealthyTable_SetFanTestMode(0) = {r if ok else 'FAIL'}（确保非 test mode）")
        time.sleep(3)

        # ---- 2. 逐档写 PWM + 全表 dump ----
        results = {}          # v -> (rpm, table)
        for v in PWM_POINTS:
            log(f"\n[2] PWM = {v}")
            # 保持 testmode=0（实测该模式下 PWM 与转速成正常比例）
            call(dll.HealthyTable_SetFanTestMode, 0)
            call(dll.HealthyTable_SetFanIndex, 0)
            ok, r = call(dll.HealthyTable_SetFanPwmDuty, v)
            log(f"    SetFanPwmDuty({v}) -> {r if ok else 'FAIL ' + str(r)}")
            time.sleep(SETTLE_S)
            rpm, t = read_rpm(), read_temp()
            log(f"    稳定后 RPM={rpm}  temp={t}")
            log(f"    开始全表 dump…")
            table, fails = dump_all(h, f"v={v}")
            results[v] = (rpm, table)
            if fails:
                log(f"    !! 失败/超时地址 {len(fails)} 个: "
                    f"{[hex(a) for a in fails[:12]]}{' …' if len(fails) > 12 else ''}")

        # ---- 3. 恢复 ----
        log("\n[3] 恢复：SetFanPwmDuty(0) + SetFanTestMode(0)")
        call(dll.HealthyTable_SetFanTestMode, 0)
        call(dll.HealthyTable_SetFanPwmDuty, 0)
        time.sleep(3)
        log(f"    恢复后 RPM={read_rpm()}  testmode="
            f"{call(dll.HealthyTable_GetFanTestMode)[1]}")

        # ---- 4. 分析 ----
        log("\n" + "=" * 74)
        log("分析结果")
        log("=" * 74)
        log("RPM 对照: " + " | ".join(
            f"v={v} -> {results[v][0]} RPM" for v in PWM_POINTS))

        addrs = sorted(set.intersection(*[set(results[v][1]) for v in PWM_POINTS]))
        changing = []
        for a in addrs:
            vals = [results[v][1][a] for v in PWM_POINTS]
            if any(x is None for x in vals):
                continue
            if len(set(vals)) > 1:
                # 单调性检查（PWM 越大值越大，或反之）
                inc = all(vals[i] <= vals[i + 1] for i in range(len(vals) - 1))
                dec = all(vals[i] >= vals[i + 1] for i in range(len(vals) - 1))
                changing.append((a, vals, inc or dec))

        log(f"\n随 PWM 变化且单调的 EC 地址（{len(changing)} 个）：")
        log(f"  {'addr':>6}  " + "  ".join(f"v={v:<4}" for v in PWM_POINTS) + "  单调")
        for a, vals, mono in sorted(changing, key=lambda x: -max(x[1])):
            log(f"  0x{a:02X}  " + "  ".join(f"0x{x:02X}  " for x in vals)
                + f"  {'是' if mono else '否'}")

        if changing:
            best = max(changing, key=lambda x: max(x[1]) - min(x[1]))
            log(f"\n★ 最大幅度变化的是 0x{best[0]:02X}："
                f"{[hex(x) for x in best[1]]}")
            log(f"  → 这很可能就是 PWM 寄存器，请把这个地址回报给 Linux 侧")
        else:
            log("\n没有找到随 PWM 变化的 EC 地址。")
            log("可能原因：")
            log("  * 该 EC 地址不在 0x00-0xFF 的 EC RAM 空间（PWM 走 EC 命令口而非 RAM）")
            log("  * IOCTL 0x80102070 只允许读部分地址（其余被驱动过滤）")
            log("  * RPM/温度寄存器被 EC 持续刷新，掩盖了 PWM 值的变化")
            log("请把本文件完整回传，Linux 侧据此换方案")

        log(f"\n完整日志已写入 {OUT}")

    finally:
        try:
            dll.ShutdownWinIo()
            log("[4] ShutdownWinIo() 完成")
        except Exception:                       # noqa: BLE001
            pass
        k32.CloseHandle(h)
        if _log_fh:
            _log_fh.close()

    print(f"\n=== 请把 {OUT} 完整回传 ===")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n中断")
        sys.exit(130)
