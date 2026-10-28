#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
asusfan.gui — 图形控制窗口

两种实现，自动选择：
  1) 原生窗口（tkinter，需要 python-tk）—— 布局与 Windows 版 FS.ahk 一一对应
  2) 本地网页界面（零依赖，只用标准库 http.server）—— 任何 Linux 有浏览器就能用

两者都只是"客户端"：真正的控制在 asusfan-daemon（root 常驻）里，
通过 Unix socket 通信。这样 GUI 不需要 root，权限最小。

界面元素（与 FS.ahk 对齐）
  顶部三张卡片 : CPU 温度 / 设定档位 / 实时转速
  模式         : 自动 / 手动
  自动参数     : 智能安静模式、安静倍速、快散倍速、升温窗口、快散时长、升温阈值、
                 符号数、启用符号飘落、检测间隔、容差、温度安全兜底（高温/恢复/转速）
  手动面板     : 30% 45% 60% 80% 100% 五个档位
  右栏         : 温度曲线（下限/上限/转速，最多 10 行，可增删）
  底部         : 应用并保存 / 关闭
"""

from __future__ import annotations

import json
import logging
import os
import socket
import sys
import threading
import time
import webbrowser
from typing import Optional

from .daemon import VERSION, rpc

LOG = logging.getLogger("asusfan.gui")

# 与 FS.ahk 相同的配色
C_KEY = "#010203"
C_CARD = "#1A2432"
C_TEXT = "#FFFFFF"
C_SUB = "#E0E8F0"
C_LINE = "#5A6A7C"
C_TEMP = "#A8C0D8"
C_MODE = "#C9B8D8"
C_RPM = "#B8D8C8"
C_WARN = "#E8A87C"

SPEED_LEVELS = [30, 45, 60, 80, 100]
ROW_MAX = 10

FIELD_DEFS = [
    # (key, label, unit, kind)
    ("quiet_factor", "安静倍速", "×", float),
    ("fast_factor", "快散倍速", "×", float),
    ("rise_window", "升温窗口", "秒", int),
    ("fast_duration", "快散时长", "秒", int),
    ("rise_threshold", "升温阈值", "°C", int),
    ("sym_count", "符号数", "", int),
]


def have_tk() -> bool:
    try:
        import tkinter  # noqa: F401
        return True
    except Exception:                                           # noqa: BLE001
        return False


def daemon_alive(sock_path: str) -> bool:
    """守护进程是否可用。

    不能用 `rpc(...).get("error") is None` 判断 —— status 响应本身
    就带一个 "error" 字段（引擎最近错误，正常时是空字符串 ""），
    `is None` 会永远为 False，导致误报"未运行"。
    """
    return not rpc(sock_path, "status").get("error")


def ensure_daemon(sock_path: str, config: str, interval: Optional[int] = None) -> bool:
    """确认守护进程在跑；不在就尝试拉起。返回是否可用。"""
    if daemon_alive(sock_path):
        return True
    LOG.warning("守护进程未运行，尝试启动…")
    import shutil
    import subprocess
    exe = shutil.which("asusfan-daemon") or shutil.which("asusfan")
    if not exe:
        exe = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "bin", "asusfan-daemon")
    cmd = [exe, "-c", config, "-s", sock_path]
    if interval:
        cmd += ["-i", str(interval)]
    try:
        if os.geteuid() == 0:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            subprocess.Popen(["sudo", "-n", *cmd],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        LOG.error("启动守护进程失败: %s", e)
        return False
    for _ in range(30):
        time.sleep(0.2)
        if daemon_alive(sock_path):
            LOG.info("守护进程已就绪")
            return True
    LOG.error("守护进程未能在 6 秒内就绪（可先手动运行: sudo asusfan-daemon）")
    return False


# ===========================================================================
# 1) 原生 tkinter 窗口
# ===========================================================================
def run_tk(sock_path: str, config: str) -> int:
    import tkinter as tk
    from tkinter import font as tkfont
    from tkinter import messagebox

    st = rpc(sock_path, "status")
    if st.get("error"):
        messagebox.showerror("风扇控制", f"无法连接控制服务:\n{st['error']}\n\n"
                                         f"请先运行: sudo asusfan-daemon")
        return 1

    def cn_font(size=10, bold=False):
        fams = set(tkfont.families())
        for fam in ("Microsoft YaHei UI", "Noto Sans CJK SC", "Source Han Sans SC",
                    "WenQuanYi Micro Hei", "DejaVu Sans"):
            if fam in fams:
                return (fam, size, "bold" if bold else "normal")
        return ("TkDefaultFont", size, "bold" if bold else "normal")

    root = tk.Tk()
    root.title(f"风扇控制 v{VERSION}")
    root.configure(bg=C_KEY)
    root.resizable(False, False)

    rows_n = max(1, min(ROW_MAX, len(st.get("curve") or [])))
    W, H = 820, 440 + (rows_n - 5) * 26
    root.geometry(f"{W}x{H}")
    try:
        icon = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "assets", "asusfan-64.png")
        if os.path.exists(icon):
            root.iconphoto(True, tk.PhotoImage(file=icon))
    except Exception:                                           # noqa: BLE001
        pass

    state = {"applied": st.get("last_applied"), "auto": st.get("mode") == "auto"}

    # ---- 标题 ----
    tk.Label(root, text=f"风扇控制  v{VERSION}", bg=C_KEY, fg=C_TEXT,
             font=cn_font(12, True)).place(x=22, y=14)

    # ---- 三张卡片 ----
    cards = [(15, "CPU 温度", C_TEMP), (280, "设定档位", C_MODE), (545, "实时转速", C_RPM)]
    card_vals = []
    for x, label, color in cards:
        f = tk.Frame(root, bg=C_CARD, width=260, height=88)
        f.place(x=x, y=62)
        f.pack_propagate(False)
        tk.Label(f, text=label, bg=C_CARD, fg=C_SUB, font=cn_font(9)).pack(pady=(6, 0))
        v = tk.Label(f, text="--", bg=C_CARD, fg=color, font=cn_font(22, True))
        v.pack()
        card_vals.append(v)

    # ---- 模式 ----
    tk.Label(root, text="模式", bg=C_KEY, fg=C_TEXT, font=cn_font(10)).place(x=20, y=163)
    mode_var = tk.StringVar(value="auto" if state["auto"] else "manual")
    tk.Radiobutton(root, text="自动", variable=mode_var, value="auto", bg=C_KEY, fg=C_TEXT,
                   selectcolor=C_CARD, activebackground=C_KEY, activeforeground=C_TEXT,
                   font=cn_font(10), command=lambda: on_mode()).place(x=72, y=158)
    tk.Radiobutton(root, text="手动", variable=mode_var, value="manual", bg=C_KEY, fg=C_TEXT,
                   selectcolor=C_CARD, activebackground=C_KEY, activeforeground=C_TEXT,
                   font=cn_font(10), command=lambda: on_mode()).place(x=156, y=158)

    # ---- 自动参数区 ----
    entries: dict[str, tk.Entry] = {}

    def add_entry(x, y, w, key, value, unit=None, ux=None):
        e = tk.Entry(root, width=8, justify="center", bg=C_CARD, fg=C_TEXT,
                     insertbackground=C_TEXT, relief="flat", font=cn_font(10))
        e.place(x=x, y=y)
        e.insert(0, str(value))
        entries[key] = e
        if unit and ux is not None:
            tk.Label(root, text=unit, bg=C_KEY, fg=C_SUB,
                     font=cn_font(9)).place(x=ux, y=y + 2)

    smart_var = tk.BooleanVar(value=bool(st["smart"]["enabled"]))
    safe_var = tk.BooleanVar(value=bool(st["safe"]["enabled"]))
    sym_var = tk.BooleanVar(value=True)

    def lbl(x, y, text, color=C_TEXT, size=9):
        tk.Label(root, text=text, bg=C_KEY, fg=color,
                 font=cn_font(size)).place(x=x, y=y)

    tk.Checkbutton(root, text="智能安静模式", variable=smart_var, bg=C_KEY, fg=C_TEXT,
                   selectcolor=C_CARD, activebackground=C_KEY, activeforeground=C_TEXT,
                   font=cn_font(9)).place(x=20, y=196)

    sm = st["smart"]
    lbl(20, 228, "安静倍速")
    add_entry(78, 226, 50, "quiet_factor", f"{sm['quiet']:.2f}", "×", 130)
    lbl(155, 228, "快散倍速")
    add_entry(218, 226, 50, "fast_factor", f"{sm['fast']:.2f}", "×", 270)
    lbl(295, 228, "升温窗口")
    add_entry(353, 226, 50, "rise_window", sm["rise_window"], "秒", 405)

    lbl(20, 256, "快散时长")
    add_entry(78, 254, 50, "fast_duration", sm["fast_duration"], "秒", 130)
    lbl(155, 256, "升温阈值")
    add_entry(213, 254, 50, "rise_threshold", sm["rise_threshold"], "°C", 265)

    lbl(20, 284, "符号数")
    add_entry(78, 282, 50, "sym_count", 12)
    tk.Checkbutton(root, text="启用符号飘落", variable=sym_var, bg=C_KEY, fg=C_TEXT,
                   selectcolor=C_CARD, activebackground=C_KEY, activeforeground=C_TEXT,
                   font=cn_font(9)).place(x=140, y=280)

    lbl(20, 312, "检测间隔")
    add_entry(88, 310, 55, "check_interval", st["check_interval"], "ms", 148)
    lbl(190, 312, "容差")
    add_entry(232, 310, 55, "tolerance", st["tolerance"], "%", 292)

    tk.Checkbutton(root, text="温度安全兜底（仅智能安静模式下生效）", variable=safe_var,
                   bg=C_KEY, fg=C_TEXT, selectcolor=C_CARD, activebackground=C_KEY,
                   activeforeground=C_TEXT, font=cn_font(9)).place(x=20, y=336)

    sf = st["safe"]
    lbl(20, 368, "高温")
    add_entry(58, 366, 50, "safe_high", int(sf["high"]), "°C", 110)
    lbl(150, 368, "恢复")
    add_entry(188, 366, 50, "safe_low", int(sf["low"]), "°C", 240)
    lbl(280, 368, "转速")
    add_entry(318, 366, 50, "safe_speed", sf["speed"], "%", 370)

    # ---- 右栏：温度曲线 ----
    CURVE_X = 420
    tk.Label(root, text="温度曲线", bg=C_KEY, fg=C_TEXT,
             font=cn_font(9)).place(x=CURVE_X, y=198)

    row_widgets = []
    row_frame = tk.Frame(root, bg=C_KEY)
    row_frame.place(x=CURVE_X + 20, y=222)

    def rebuild_rows(curve):
        nonlocal row_widgets
        for w in row_widgets:
            w.destroy()
        row_widgets = []
        for r in curve:
            f = tk.Frame(row_frame, bg=C_KEY)
            f.pack(anchor="w", pady=1)
            es = []
            for val, w in ((r[0], 8), (r[1], 8), (r[2], 8)):
                e = tk.Entry(f, width=w, justify="center", bg=C_CARD, fg=C_TEXT,
                             insertbackground=C_TEXT, relief="flat", font=cn_font(10))
                e.insert(0, "" if val in (None, 999, "999") else str(int(val)))
                e.pack(side="left", padx=2)
                es.append(e)
            row_widgets.append((f, es))

    rebuild_rows(st.get("curve") or [])

    def add_row():
        if len(row_widgets) >= ROW_MAX:
            return
        rebuild_rows([[int(e.get() or 0) for e in es] for _, es in row_widgets]
                     + [[(int(row_widgets[-1][1][0].get()) if row_widgets else 60), 999, 100]])

    def del_row(idx):
        cur = [[e.get(), e2.get(), e3.get()] for _, (e, e2, e3) in enumerate(row_widgets)]
        if len(cur) <= 1:
            return
        cur.pop(idx)
        rebuild_rows([[float(a or 0), float(b) if b else 999, int(c or 0)] for a, b, c in cur])

    tk.Button(root, text="+ 添加档位", bg=C_CARD, fg=C_TEXT, relief="flat",
              font=cn_font(9), command=add_row).place(x=CURVE_X + 270, y=196)

    hint = tk.Label(root, text="上限留空 = 该区间以上（仅最后一行可留空）",
                    bg=C_KEY, fg=C_SUB, font=cn_font(8))
    hint.place(x=CURVE_X, y=222 + 26 * rows_n + 4)

    # ---- 手动面板 ----
    manual_frame = tk.Frame(root, bg=C_KEY)
    manual_frame.place(x=20, y=196)
    tk.Label(manual_frame, text="手动档位（点击即时生效）", bg=C_KEY, fg=C_SUB,
             font=cn_font(9)).pack(anchor="w")
    lv_frame = tk.Frame(manual_frame, bg=C_KEY)
    lv_frame.pack(anchor="w", pady=8)

    def set_level(lv):
        rpc(sock_path, "set_speed", speed=lv)
        mode_var.set("manual")
        state["auto"] = False

    for lv in SPEED_LEVELS:
        tk.Button(lv_frame, text=f"{lv}%", width=7, height=2, bg=C_CARD, fg=C_TEXT,
                  relief="flat", font=cn_font(10), command=lambda v=lv: set_level(v)
                  ).pack(side="left", padx=3)
    tk.Label(manual_frame, text="当前档位会写入配置文件，重启后保持", bg=C_KEY, fg=C_SUB,
             font=cn_font(9)).pack(anchor="w", pady=4)
    tk.Label(manual_frame, text="检测间隔 / 容差 与自动模式共用上方数值", bg=C_KEY, fg=C_SUB,
             font=cn_font(8)).pack(anchor="w")

    # ---- 底部按钮 ----
    def collect() -> dict:
        def num(key, kind, dflt):
            try:
                return kind(entries[key].get())
            except (KeyError, ValueError):
                return dflt
        curve = []
        for _, (e1, e2, e3) in row_widgets:
            try:
                curve.append([float(e1.get()), float(e2.get()) if e2.get().strip() else "", int(e3.get())])
            except ValueError:
                continue
        return {
            "auto_mode": mode_var.get() == "auto",
            "check_interval": num("check_interval", int, 2000),
            "tolerance": num("tolerance", int, 3),
            "manual_speed": int(st.get("manual_speed") or 45),
            "smart_quiet": bool(smart_var.get()),
            "quiet_factor": num("quiet_factor", float, 0.5),
            "fast_factor": num("fast_factor", float, 1.2),
            "fast_duration": num("fast_duration", int, 120),
            "rise_threshold": num("rise_threshold", int, 3),
            "rise_window": num("rise_window", int, 180),
            "sym_enabled": bool(sym_var.get()),
            "sym_count": num("sym_count", int, 12),
            "safe_enabled": bool(safe_var.get()),
            "safe_high": num("safe_high", int, 85),
            "safe_low": num("safe_low", int, 65),
            "safe_speed": num("safe_speed", int, 100),
            "curve": curve,
        }

    def apply_cfg():
        res = rpc(sock_path, "set_config", config=collect())
        if res.get("error"):
            messagebox.showerror("风扇控制", f"保存失败: {res['error']}")
            return
        refresh()

    def close_win():
        root.destroy()

    tk.Button(root, text="应用并保存", bg=C_CARD, fg=C_TEXT, relief="flat",
              font=cn_font(10), width=18, height=2, command=apply_cfg).place(x=20, y=H - 52)
    tk.Button(root, text="关闭", bg=C_CARD, fg=C_TEXT, relief="flat",
              font=cn_font(10), width=18, height=2, command=close_win).place(x=200, y=H - 52)

    # ---- 刷新 ----
    def refresh():
        s = rpc(sock_path, "status")
        if s.get("error"):
            return
        temp = s.get("cpu_temp")
        card_vals[0].config(text="--" if temp is None else f"{temp:.0f}°C")
        mode = s.get("mode")
        if mode == "manual":
            card_vals[1].config(text=f"手动 {s.get('manual_speed')}%")
        elif s.get("guard_active"):
            card_vals[1].config(text=f"兜底 {s['safe']['speed']}%", fg=C_WARN)
        else:
            tag = "快散" if s.get("fast_active") else "安静"
            la = s.get("last_applied")
            card_vals[1].config(text=f"{tag} {'--' if la in (None, -1) else str(la)+'%'}", fg=C_MODE)
        rpm = s.get("fan_rpm")
        pct = s.get("fan_percent")
        if rpm is not None:
            card_vals[2].config(text=f"{rpm} RPM")
        elif pct is not None:
            card_vals[2].config(text=f"{pct}%")
        elif s.get("last_applied", -1) >= 0:
            card_vals[2].config(text=f"{s['last_applied']}%")
        else:
            card_vals[2].config(text="--")
        state["applied"] = s.get("last_applied")

    def on_mode():
        rpc(sock_path, "set_mode", mode=mode_var.get())

    def tick():
        try:
            refresh()
        except Exception:                                       # noqa: BLE001
            LOG.exception("刷新失败")
        root.after(1000, tick)

    tick()
    root.mainloop()
    return 0


# ===========================================================================
# 2) 本地网页界面（零依赖）
# ===========================================================================
WEB_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>风扇控制 v%(ver)s</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
 :root{--key:#010203;--card:#1A2432;--text:#FFF;--sub:#E0E8F0;--line:#5A6A7C;
       --temp:#A8C0D8;--mode:#C9B8D8;--rpm:#B8D8C8;--warn:#E8A87C}
 *{box-sizing:border-box}
 body{margin:0;background:var(--key);color:var(--text);
      font-family:"Noto Sans CJK SC","Microsoft YaHei UI",system-ui,sans-serif;font-size:13px}
 .wrap{width:820px;margin:18px auto;padding:0 0 24px}
 h1{font-size:17px;margin:0 0 16px}
 .cards{display:flex;gap:5px}
 .card{background:var(--card);width:260px;height:88px;border-radius:6px;text-align:center}
 .card .lbl{color:var(--sub);font-size:12px;padding-top:8px}
 .card .val{font-size:30px;font-weight:700;padding-top:6px}
 .val.temp{color:var(--temp)} .val.mode{color:var(--mode)} .val.rpm{color:var(--rpm)}
 .val.warn{color:var(--warn)}
 .row{display:flex;gap:24px;margin-top:14px}
 .col{flex:1}
 label{color:var(--text)} .dim{color:var(--sub)}
 input[type=text],input[type=number]{background:var(--card);color:var(--text);border:0;
      border-bottom:1px solid var(--line);width:56px;text-align:center;padding:3px;font-size:13px}
 input[type=checkbox]{accent-color:#7A8EA6}
 fieldset{border:1px solid var(--line);border-radius:6px;margin:10px 0;padding:10px}
 legend{color:var(--sub);padding:0 6px}
 .grid{display:grid;grid-template-columns:repeat(3,1fr);gap:8px 12px;align-items:center}
 /* 表头与数据行共用同一个 grid 定义，保证三列与输入框严格对齐 */
 .curve-head,.curve-row{display:grid;grid-template-columns:64px 64px 64px 28px;
                        gap:4px;align-items:center}
 .curve-head{color:var(--sub);font-size:11px;margin-bottom:5px}
 .curve-head span{text-align:center;line-height:1.2}
 .curve-row{margin-bottom:3px}
 .curve-row input{width:100%%;box-sizing:border-box}
 .curve-row button{padding:7px 0;width:100%%;line-height:1}
 .levels{display:flex;gap:6px;margin:8px 0}
 button{background:var(--card);color:var(--text);border:1px solid var(--line);
        border-radius:5px;padding:7px 12px;cursor:pointer;font-size:13px}
 button:hover{border-color:var(--sub)}
 button.lv{width:70px;padding:10px 0;font-size:14px}
 button.primary{padding:9px 22px}
 .hint{color:var(--sub);font-size:11px;margin-top:4px}
 #msg{margin-top:10px;color:var(--warn);font-size:12px;min-height:16px}
</style>
<script>window.__CURVE__=%(curve_json)s;</script>
</head><body><div class="wrap">
<h1>风扇控制 v%(ver)s</h1>
<div class="cards">
 <div class="card"><div class="lbl">CPU 温度</div><div class="val temp" id="temp">%(init_temp)s</div></div>
 <div class="card"><div class="lbl">设定档位</div><div class="val mode" id="mode">%(init_mode)s</div></div>
 <div class="card"><div class="lbl">实时转速</div><div class="val rpm" id="rpm">%(init_rpm)s</div></div>
</div>

<div class="row">
 <div class="col">
  <div style="margin-bottom:6px">模式：
   <label><input type="radio" name="mode" value="auto" %(auto_ck)s> 自动</label>
   <label><input type="radio" name="mode" value="manual" %(manual_ck)s> 手动</label>
  </div>
  <fieldset><legend>自动参数</legend>
   <label><input type="checkbox" id="smart_quiet" %(smart_ck)s> 智能安静模式</label>
   <div class="grid" style="margin-top:8px">
    <label>安静倍速 <input type="text" id="quiet_factor" value="%(quiet_factor)s"> ×</label>
    <label>快散倍速 <input type="text" id="fast_factor" value="%(fast_factor)s"> ×</label>
    <label>升温窗口 <input type="text" id="rise_window" value="%(rise_window)s"> 秒</label>
    <label>快散时长 <input type="text" id="fast_duration" value="%(fast_duration)s"> 秒</label>
    <label>升温阈值 <input type="text" id="rise_threshold" value="%(rise_threshold)s"> °C</label>
    <label>符号数 <input type="text" id="sym_count" value="%(sym_count)s"></label>
    <label>检测间隔 <input type="text" id="check_interval" value="%(check_interval)s"> ms</label>
    <label>容差 <input type="text" id="tolerance" value="%(tolerance)s"> %%</label>
    <label><input type="checkbox" id="sym_enabled"> 启用符号飘落</label>
   </div>
  </fieldset>
  <fieldset><legend>温度安全兜底（仅智能安静模式下生效）</legend>
   <label><input type="checkbox" id="safe_enabled" %(safe_ck)s> 启用</label>
   <div class="grid" style="margin-top:8px">
    <label>高温 <input type="text" id="safe_high" value="%(safe_high)s"> °C</label>
    <label>恢复 <input type="text" id="safe_low" value="%(safe_low)s"> °C</label>
    <label>转速 <input type="text" id="safe_speed" value="%(safe_speed)s"> %%</label>
   </div>
  </fieldset>
  <fieldset><legend>手动档位（点击即时生效）</legend>
   <div class="levels">
    <button class="lv" onclick="setLevel(30)">30%%</button>
    <button class="lv" onclick="setLevel(45)">45%%</button>
    <button class="lv" onclick="setLevel(60)">60%%</button>
    <button class="lv" onclick="setLevel(80)">80%%</button>
    <button class="lv" onclick="setLevel(100)">100%%</button>
   </div>
   <div class="hint">当前档位会写入配置文件，重启后保持</div>
  </fieldset>
 </div>

 <div class="col">
  <fieldset><legend>温度曲线</legend>
   <div class="curve-head">
    <span>下限 °C</span><span>上限 °C</span><span>转速 %%</span><span></span>
   </div>
   <div id="curve">%(curve_rows)s</div>
   <button onclick="addRow()">+ 添加档位</button>
   <div class="hint">上限留空 = 该区间以上（仅最后一行可留空）</div>
  </fieldset>
  <fieldset><legend>硬件</legend>
   <div class="dim" id="hw">%(init_hw)s</div>
  </fieldset>
 </div>
</div>

<div style="margin-top:14px">
 <button class="primary" onclick="save()">应用并保存</button>
 <button class="primary" onclick="window.close()">关闭</button>
 <span id="msg"></span>
</div>
<script>
const SOCK_API="/api";
let curve=window.__CURVE__||[];
function el(id){return document.getElementById(id)}
function msg(t,ok){const m=el("msg");m.textContent=t;m.style.color=ok?"#B8D8C8":"#E8A87C";
  clearTimeout(m._t);m._t=setTimeout(()=>m.textContent="",4000)}
function num(id,d){const v=parseFloat(el(id).value);return isNaN(v)?d:v}
async function api(cmd,args){const r=await fetch(SOCK_API,{method:"POST",
  headers:{"Content-Type":"application/json"},body:JSON.stringify({cmd,args:args||{}})});
  return await r.json()}
function renderCurve(){
 const c=el("curve");c.innerHTML="";
 curve.forEach((r,i)=>{
  const d=document.createElement("div");d.className="curve-row";
  d.innerHTML=`<input type="text" value="${r[0]??""}" oninput="curve[${i}][0]=this.value">
   <input type="text" value="${(r[1]===null||r[1]===999||r[1]==="")?"":r[1]}" oninput="curve[${i}][1]=this.value">
   <input type="text" value="${r[2]??""}" oninput="curve[${i}][2]=this.value">
   <button onclick="delRow(${i})">×</button>`;
  c.appendChild(d);
 });
}
function addRow(){const last=curve[curve.length-1]||[60,999,100];
  if(curve.length>=10){msg("最多 10 个档位",false);return}
  curve.push([parseFloat(last[0])||60,999,100]);renderCurve()}
function delRow(i){if(curve.length<=1){msg("至少保留一个档位",false);return}
  curve.splice(i,1);renderCurve()}
async function setLevel(v){const r=await api("set_speed",{speed:v});
  if(!r.error){document.querySelector('input[name=mode][value=manual]').checked=true;
    msg("已切换到手动 "+v+"%%",true);refresh()}}
function collect(){return{
  auto_mode:document.querySelector('input[name=mode]:checked').value==="auto",
  check_interval:num("check_interval",2000), tolerance:num("tolerance",3),
  manual_speed:window._manual||45,
  smart_quiet:el("smart_quiet").checked, quiet_factor:num("quiet_factor",0.5),
  fast_factor:num("fast_factor",1.2), fast_duration:num("fast_duration",120),
  rise_threshold:num("rise_threshold",3), rise_window:num("rise_window",180),
  sym_enabled:el("sym_enabled").checked, sym_count:num("sym_count",12),
  safe_enabled:el("safe_enabled").checked, safe_high:num("safe_high",85),
  safe_low:num("safe_low",65), safe_speed:num("safe_speed",100),
  curve:curve.map(r=>[parseFloat(r[0])||0,(r[1]===""||r[1]===null||r[1]===undefined)?null:parseFloat(r[1]),parseInt(r[2])||0])
}}
async function save(){const r=await api("set_config",{config:collect()});
  if(r.error){msg("保存失败: "+r.error,false)}else{msg("已保存并应用",true);refresh()}}
document.querySelectorAll('input[name=mode]').forEach(x=>x.addEventListener("change",async e=>{
  await api("set_mode",{mode:e.target.value});refresh()}));
async function refresh(){
 const s=await api("status");if(s.error){msg(s.error,false);return}
 el("temp").textContent=s.cpu_temp==null?"--":Math.round(s.cpu_temp)+"°C";
 const mode=el("mode");
 if(s.mode==="manual"){mode.textContent="手动 "+s.manual_speed+"%%";mode.className="val mode";
   window._manual=s.manual_speed;
   document.querySelector('input[name=mode][value=manual]').checked=true}
 else if(s.guard_active){mode.textContent="兜底 "+s.safe.speed+"%%";mode.className="val mode warn"}
 else{const la=(s.last_applied==null||s.last_applied<0)?"--":s.last_applied+"%%";
   mode.textContent=(s.fast_active?"快散 ":"安静 ")+la;mode.className="val mode"}
 const pct=el("rpm");
 // 优先显示真实转速（RPM）；没有 RPM 时退回等效百分比
 if(s.fan_rpm!=null){ pct.textContent=s.fan_rpm+" RPM"; pct.style.fontSize=""; }
 else if(s.fan_percent!=null){ pct.textContent=s.fan_percent+"%%"; pct.style.fontSize=""; }
 else if(s.last_applied>=0){ pct.textContent=s.last_applied+"%%"; }
 else { pct.textContent="--"; }
 window._curve=s.curve;
 if(!window._curveInit){curve=(s.curve||[]).map(r=>[r[0],r[1],r[2]]);renderCurve();
   window._curveInit=true;
   const b=s.fan_backend||{};el("hw").innerHTML=
     "机型: "+(s.machine||"?")+"<br>后端: "+b.backend+" ("+(b.source||"")+")"+
     "<br>CPU 温度源: "+(s.cpu_chip||"?")+" "+((s.cpu_sensor||""))+
     "<br>"+(b.note||"")}
 if(s.reason)el("hw").title=s.reason
}
setInterval(refresh,1000);refresh();
</script></div></body></html>
"""


def render_web(status: dict) -> str:
    sm = status.get("smart") or {}
    sf = status.get("safe") or {}
    b = status.get("fan_backend") or {}
    # SSR：首屏就带数据，避免打开时一片 "--"
    t = status.get("cpu_temp")
    init_temp = "%.0f°C" % t if t is not None else "--"
    rpm_v = status.get("fan_rpm")
    pc_v = status.get("fan_percent")
    if rpm_v is not None:
        init_rpm = f"{rpm_v} RPM"
    elif pc_v is not None:
        init_rpm = f"{pc_v}%%"
    elif status.get("last_applied", -1) >= 0:
        init_rpm = f"{status['last_applied']}%%"
    else:
        init_rpm = "--"
    if status.get("mode") == "manual":
        init_mode = "手动 %s%%" % status.get("manual_speed")
    elif status.get("guard_active"):
        init_mode = "兜底 %s%%" % sf.get("speed")
    elif status.get("mode") == "auto":
        tag = "快散" if status.get("fast_active") else "安静"
        la = status.get("last_applied")
        init_mode = f"{tag} " + ("--" if la in (None, -1) else f"{la}%")
    else:
        init_mode = "--"
    # 温度曲线行（SSR，首屏即可见/可编辑）
    curve_rows = []
    for i, r in enumerate(status.get("curve") or []):
        lo, hi, sp = (list(r) + [0, 999, 50])[:3]
        hi_v = "" if (hi is None or float(hi) >= 999) else str(int(float(hi)))
        curve_rows.append(
            '<div class="curve-row">'
            f'<input type="text" value="{int(float(lo))}" oninput="curve[{i}][0]=this.value">'
            f'<input type="text" value="{hi_v}" oninput="curve[{i}][1]=this.value">'
            f'<input type="text" value="{int(sp)}" oninput="curve[{i}][2]=this.value">'
            f'<button onclick="delRow({i})">&times;</button></div>')
    curve_json = json.dumps(
        [[float(r[0]), (None if (r[1] is None or float(r[1]) >= 999) else float(r[1])), int(r[2])]
         for r in (status.get("curve") or [])])
    init_hw = (f"机型: {status.get('machine','?')}<br>"
               f"后端: {b.get('backend','?')} ({b.get('source','')})<br>"
               f"CPU 温度源: {status.get('cpu_chip','?')}<br>"
               f"{b.get('note','')}")
    return WEB_HTML % {
        "ver": VERSION,
        "init_temp": init_temp,
        "init_mode": init_mode,
        "init_rpm": init_rpm,
        "init_hw": init_hw,
        "curve_rows": "".join(curve_rows),
        "curve_json": curve_json,
        "auto_ck": "checked" if status.get("mode") == "auto" else "",
        "manual_ck": "checked" if status.get("mode") != "auto" else "",
        "smart_ck": "checked" if sm.get("enabled") else "",
        "safe_ck": "checked" if sf.get("enabled") else "",
        "quiet_factor": f"{sm.get('quiet', 0.5):.2f}",
        "fast_factor": f"{sm.get('fast', 1.2):.2f}",
        "rise_window": sm.get("rise_window", 180),
        "fast_duration": sm.get("fast_duration", 120),
        "rise_threshold": sm.get("rise_threshold", 3),
        "sym_count": 12,
        "check_interval": status.get("check_interval", 2000),
        "tolerance": status.get("tolerance", 3),
        "safe_high": int(sf.get("high", 85)),
        "safe_low": int(sf.get("low", 65)),
        "safe_speed": sf.get("speed", 100),
    }


NODAEMON_HTML = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>风扇控制 — 未连接</title><style>
body{background:#010203;color:#FFF;font-family:"Noto Sans CJK SC",system-ui,sans-serif;
     display:flex;align-items:center;justify-content:center;height:100vh;margin:0}
.box{background:#1A2432;padding:28px 34px;border-radius:10px;max-width:620px;line-height:1.9}
h1{font-size:19px;margin:0 0 12px;color:#E8A87C}
code{background:#010203;padding:3px 8px;border-radius:4px;color:#B8D8C8}
a{color:#A8C0D8}
</style>
<script>window.__CURVE__=%(curve_json)s;</script>
</head><body><div class="box">
<h1>控制服务未运行</h1>
图形界面连不上 <code>%(sock)s</code>，所以现在无法控制风扇。<br>
请在终端里启动控制服务（需要 root，因为要读写 EC / sysfs）：<br>
<pre><code>sudo asusfan-daemon</code></pre>
或者安装并启用开机自启：<br>
<pre><code>sudo systemctl enable --now asusfan</code></pre>
<div style="color:#E0E8F0;font-size:12px;margin-top:14px">%(err)s</div>
<div style="margin-top:16px"><a href="javascript:location.reload()">重新检测</a></div>
</div></body></html>
"""


def run_web(sock_path: str, host: str = "127.0.0.1", port: int = 8737,
            open_browser: bool = True) -> int:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):                              # noqa: A003
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):                                       # noqa: N802
            if self.path in ("/", "/index.html"):
                st = rpc(sock_path, "status")
                if st.get("error"):
                    body = NODAEMON_HTML % {"sock": sock_path, "err": st["error"]}
                    self._send(503, body.encode("utf-8"), "text/html; charset=utf-8")
                    return
                self._send(200, render_web(st).encode("utf-8"), "text/html; charset=utf-8")
            elif self.path.startswith("/assets/"):
                p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                 self.path.lstrip("/"))
                if os.path.isfile(p):
                    self._send(200, open(p, "rb").read(), "image/png")
                else:
                    self._send(404, b"not found", "text/plain")
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self):                                      # noqa: N802
            if self.path != "/api":
                self._send(404, b"not found", "text/plain")
                return
            n = int(self.headers.get("Content-Length", 0))
            try:
                req = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                req = {}
            res = rpc(sock_path, req.get("cmd", "status"), **(req.get("args") or {}))
            self._send(200, json.dumps(res, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

    srv = ThreadingHTTPServer((host, port), Handler)
    url = f"http://{host}:{port}/"
    print(f"图形界面已在 {url} 启动（Ctrl+C 退出）")
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


def run_gui(config: str, sock_path: str, port: int = 8737, web: bool = False) -> int:
    ensure_daemon(sock_path, config)
    if not web and have_tk():
        try:
            return run_tk(sock_path, config)
        except Exception:                                       # noqa: BLE001
            LOG.exception("原生窗口启动失败，回退到网页界面")
    elif not web and not have_tk():
        print("未安装 python-tk（Arch: sudo pacman -S python-tk），改用网页界面。")
    return run_web(sock_path, port=port)


def main(argv: Optional[list[str]] = None) -> int:
    import argparse
    from .daemon import DEFAULT_CONFIG, DEFAULT_SOCKET
    ap = argparse.ArgumentParser(prog="asusfan-gui", description="风扇控制图形窗口")
    ap.add_argument("-c", "--config", default=DEFAULT_CONFIG)
    ap.add_argument("-s", "--socket", default=DEFAULT_SOCKET)
    ap.add_argument("-p", "--port", type=int, default=8737)
    ap.add_argument("--web", action="store_true", help="强制使用本地网页界面")
    ap.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    ap.add_argument("--interval", type=int, default=None, help="覆盖检测间隔(ms)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%F %T")
    ensure_daemon(args.socket, args.config, args.interval)
    if not args.web and have_tk():
        try:
            return run_tk(args.socket, args.config)
        except Exception:                                       # noqa: BLE001
            LOG.exception("原生窗口失败，回退网页界面")
    elif not args.web:
        print("未安装 python-tk（Arch: sudo pacman -S python-tk）→ 使用网页界面。"
              "\n网页界面无需任何额外依赖，功能完全一致。")
    return run_web(args.socket, port=args.port, open_browser=not args.no_browser)


if __name__ == "__main__":
    sys.exit(main())
