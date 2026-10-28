# -*- coding: utf-8 -*-
"""
win_fan_probe.py — 在 Windows 上直接调用 AsusWinIO64.dll，测出 FS.ahk 背后真正发生了什么

为什么要它
    FS.ahk 只是调度器：它执行
        schtasks /change /tn "AsusFanSet" /tr "AsusFanControl.exe --set-fan-speeds=N"
        schtasks /run /tn "AsusFanSet"
    真正的动作在 AsusFanControl.exe → AsusWinIO64.dll。
    这个 DLL 与风扇有关的导出只有：
        InitializeWinIo / ShutdownWinIo
        HealthyTable_FanCounts       读风扇数量
        HealthyTable_FanRPM          读转速      ← 关键
        HealthyTable_SetFanIndex     选风扇
        HealthyTable_SetFanPwmDuty   设 PWM 占空比
        HealthyTable_SetFanTestMode  进入/退出测试模式
        HealthyTable_GetFanTestMode
    直接调用它们就能回答三个问题（不靠耳朵）：
        1) Windows 上能不能读到真实 RPM
        2) SetFanPwmDuty 的值域是 0..100 还是 0..255
        3) 写入后 RPM 是否真的变化

用法（Windows 上）
    1) 把本文件复制到 E:\\AsusFanControl\\（与 AsusWinIO64.dll 同目录）
    2) 用【管理员身份】打开 PowerShell 或 CMD
    3) cd E:\\AsusFanControl
       python win_fan_probe.py            （若无 python，见下方"没装 Python"）
    4) 把完整输出贴回来

没装 Python 怎么办
    先只用耳朵做一个 30 秒对照（同样有用）：
      a. 让机器热起来：跑几分钟压力测试 / 游戏 / 编译
      b. 在 FS.ahk 里手动设 10%，停 15 秒，记住声音
      c. 再设 100%，停 15 秒，比较声音
    两者听不出区别 → 说明调档位本身没生效（和 Linux 侧结论一致）
    明显变响          → 说明 Windows 真的能控制，汇报给我，我换方案

注意
    * 需要管理员权限（DLL 装 WinIO 驱动要提权）
    * 建议热机后再跑，冷机时风扇本来就不转，测不出差异
    * 脚本结束时尽力恢复"自动"状态
"""

import ctypes
import os
import sys
import time

DLL = "AsusWinIO64.dll"


def load(path: str):
    last = None
    for conv in (ctypes.WinDLL, ctypes.CDLL):
        try:
            return conv(path)
        except OSError as e:
            last = e
    raise last


def try_call(fn, *args):
    try:
        return True, fn(*args)
    except Exception as e:                      # noqa: BLE001
        return False, str(e)


def main() -> int:
    here = os.path.dirname(os.path.abspath(__file__))
    cand = os.path.join(here, DLL)
    dll_path = cand if os.path.exists(cand) else DLL
    print(f"[0] 加载 {dll_path}")
    try:
        dll = load(dll_path)
    except Exception as e:                      # noqa: BLE001
        print(f"    失败: {e}")
        print("    请把本脚本放到 AsusFanControl.exe / AsusWinIO64.dll 同目录")
        return 1
    print("    成功")

    print("\n[1] InitializeWinIo()")
    ok = False
    for args in ((), (None,), (0,)):
        good, r = try_call(dll.InitializeWinIo, *args)
        if good:
            print(f"    成功（{len(args)} 参数），返回 {r}")
            ok = True
            break
    if not ok:
        print("    失败 —— 多半是没提权。请用【管理员身份】的终端重跑")
        return 1

    try:
        print("\n[2] HealthyTable_FanCounts()")
        for args in ((), (None,), (ctypes.c_uint(0),),
                     (ctypes.pointer(ctypes.c_uint()),)):
            good, r = try_call(dll.HealthyTable_FanCounts, *args)
            if good:
                print(f"    返回 {r}")
                break
        else:
            print("    调用失败")

        num = ctypes.c_uint(0)
        ptr = ctypes.pointer(num)

        print("\n[3] HealthyTable_FanRPM() —— Windows 能否读到真实转速")
        for label, args in (("无参", ()), ("(0)", (0,)), ("(ptr)", (ptr,)),
                            ("(0,ptr)", (0, ptr)), ("(ptr,0)", (ptr, 0))):
            good, r = try_call(dll.HealthyTable_FanRPM, *args)
            if good:
                try:
                    extra = f"   out={num.value}"
                except Exception:               # noqa: BLE001
                    extra = ""
                print(f"    {label:8} -> {r}{extra}")

        print("\n[4] HealthyTable_SetFanIndex(0)")
        for args in ((0,), (ctypes.c_uint(0),)):
            good, r = try_call(dll.HealthyTable_SetFanIndex, *args)
            if good:
                print(f"    返回 {r}")
                break
        else:
            print("    调用失败")

        print("\n[5] HealthyTable_SetFanPwmDuty(v) 扫描 + 读 RPM")
        print(f"    {'写入':>6} {'返回':>10} {'RPM':>10}")
        prev = None
        for v in (0, 25, 50, 75, 100, 150, 200, 255):
            good, r = try_call(dll.HealthyTable_SetFanPwmDuty, v)
            time.sleep(2.0)
            rpm = ""
            for args in ((0, ptr), (ptr,), (0,)):
                g2, r2 = try_call(dll.HealthyTable_FanRPM, *args)
                if g2:
                    rpm = r2 if isinstance(r2, int) else num.value
                    break
            print(f"    {v:>6} {(str(r) if good else 'FAIL'):>10} {str(rpm):>10}")
            if rpm != "" and prev is not None and rpm != prev:
                print(f"           ^^^ RPM 变化: {prev} → {rpm}")
            if rpm != "":
                prev = rpm

        print("\n[6] 恢复自动")
        for nm in ("SetFanTestMode",):
            for args in ((0,), (ctypes.c_uint(0),)):
                good, r = try_call(getattr(dll, "HealthyTable_" + nm), *args)
                if good:
                    print(f"    {nm}(0) -> {r}")
                    break
        try_call(dll.HealthyTable_SetFanPwmDuty, 0)
        print("    已尝试恢复")
    finally:
        try:
            dll.ShutdownWinIo()
            print("\n[7] ShutdownWinIo() 完成")
        except Exception:                       # noqa: BLE001
            pass

    print("""
============================================================
 请把完整输出贴回来。关键看两处：
   [3] Windows 能否读到非 0、会变化的 RPM
   [5] 写入 0 与 255 时 RPM 是否跟着变

   RPM 完全不变  → 连 Windows 这边调档位也不影响转速，
                   你感受到的"有效"来自自动温控框架（曲线+兜底）
   RPM 明显变化  → 说明确实有可写通道，请把输出给我，
                   我在 Linux 侧照抄同样的调用
============================================================""")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
