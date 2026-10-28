#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
asusfan/qtgui.py — 基于 PyQt6 的桌面控制界面（终端输入 `FS` 启动）

特点
    * 底层寄存器读写全部封装在 asusfan/ec_direct.py 里（自包含）
    * 自带控制循环（QTimer），不依赖 asusfan 守护进程
    * 系统托盘常驻，可设开机自启；关闭窗口不退出，点击托盘图标唤回
    * 单实例：重复启动会把已有窗口唤到前台
    * 参数与 FS.ahk 完全对应（曲线/智能安静/快散/高温兜底）

用法
    FS                      打开界面（推荐）
    FS --tray               启动后直接最小化到托盘（开机自启用）
    FS --bridge-sock PATH   指定 ec_bridge socket
    FS --direct             强制走直接端口 I/O（需要 root/cap_sys_rawio）
"""

from __future__ import annotations

import argparse
import atexit
import signal
import logging
import os
import sys
import time
from typing import Optional

try:
    from PyQt6.QtCore import (QObject, Qt, QTimer, pyqtSignal)
    from PyQt6.QtGui import (QAction, QColor, QFont, QIcon, QPainter, QPixmap)
    from PyQt6.QtNetwork import QLocalServer, QLocalSocket
    from PyQt6.QtWidgets import (QAbstractItemView, QApplication, QButtonGroup,
                                 QCheckBox, QDoubleSpinBox, QFrame, QGridLayout,
                                 QGroupBox, QHBoxLayout, QHeaderView, QLabel,
                                 QMainWindow, QMenu, QMessageBox, QPushButton,
                                 QRadioButton, QScrollArea, QSizePolicy, QSpinBox,
                                 QSystemTrayIcon, QTableWidget,
                                 QTableWidgetItem, QVBoxLayout, QWidget)
except ImportError as e:                        # noqa: BLE001
    sys.stderr.write(
        f"缺少 PyQt6：{e}\n\n请先安装：\n"
        "    sudo pacman -S python-pyqt6\n\n"
        "（或改用网页界面：asusfan-gui）\n")
    raise SystemExit(2)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from asusfan.ec_direct import (DEFAULT_BRIDGE_SOCK, EcAccess, PWM_MIN_SPIN)  # noqa: E402
from asusfan.engine import (MODE_AUTO, MODE_MANUAL, SPEED_LEVELS, Config,  # noqa: E402
                            CurveRow, Engine, load_config, sort_curve)
from asusfan.hw import discover_sensors, pick_cpu_sensor, product_name  # noqa: E402

LOG = logging.getLogger("asusfan.qtgui")

CONFIG_PATH = "/etc/asusfan/config.ini"
USER_CONFIG = os.path.expanduser("~/.config/asusfan/config.ini")
SINGLE_KEY = "asusfan-qtgui-single"

# --------------------------------------------------------------------------- 样式
QSS = """
QWidget { background:#12161c; color:#dfe6ef; font-size:13px; }
QMainWindow, QDialog { background:#0f1319; }
QGroupBox { border:1px solid #2b3542; border-radius:8px; margin-top:14px;
            padding:10px 10px 8px 10px; }
QGroupBox::title { subcontrol-origin:margin; left:10px; padding:0 6px; color:#8fa3ba; }
QLabel#title { font-size:19px; font-weight:600; color:#e8eef7; }
QLabel#sub   { color:#7d8fa6; }
QFrame#card  { background:#1a2029; border:1px solid #2b3542; border-radius:10px; }
QLabel#cardLbl { color:#8fa3ba; font-size:12px; }
QLabel#cardVal { font-size:26px; font-weight:700; color:#8fd0ff; }
QLabel#cardValWarm { font-size:26px; font-weight:700; color:#ffb454; }
QLabel#cardValRpm { font-size:26px; font-weight:700; color:#7ee787; }
QPushButton { background:#1e2733; border:1px solid #33404f; border-radius:6px;
              padding:7px 14px; }
QPushButton:hover { background:#26313f; }
QPushButton:pressed { background:#2f3d4d; }
QPushButton#primary { background:#1f6feb; border-color:#1f6feb; color:#fff;
                      font-weight:600; }
QPushButton#primary:hover { background:#2f7ffb; }
QPushButton#lvl { min-width:62px; }
QPushButton#lvlOn { background:#1f6feb; border-color:#1f6feb; color:#fff;
                    font-weight:700; min-width:62px; }
QSpinBox, QDoubleSpinBox { background:#1a2029; border:1px solid #33404f;
                           border-radius:5px; padding:4px 8px; min-width:92px; }
QSpinBox::up-button, QDoubleSpinBox::up-button,
QSpinBox::down-button, QDoubleSpinBox::down-button { width:16px; }
QSpinBox:focus, QDoubleSpinBox:focus { border-color:#1f6feb; }
QCheckBox::indicator { width:15px; height:15px; }
QCheckBox::indicator:unchecked { border:1px solid #4a586b; border-radius:3px;
                                 background:#1a2029; }
QCheckBox::indicator:checked { border:1px solid #1f6feb; border-radius:3px;
                               background:#1f6feb; }
QTableWidget { background:#161b22; border:1px solid #2b3542; border-radius:6px;
               gridline-color:#242c38; }
QHeaderView::section { background:#1a2029; color:#8fa3ba; border:0;
                       border-right:1px solid #242c38; padding:5px; }
QTableWidget::item:selected { background:#1f395f; }
QMenu { background:#1a2029; border:1px solid #2b3542; }
QMenu::item:selected { background:#26313f; }
QScrollBar:vertical { background:#141a22; width:10px; }
QScrollBar::handle:vertical { background:#33404f; border-radius:5px; min-height:24px; }
"""


# ===========================================================================
# 控制服务：封装硬件访问 + 控制循环
# ===========================================================================
class FanService(QObject):
    """把 EcAccess（寄存器）与 Engine（决策）组合成一个后台服务。

    GUI 只与本对象交互，不直接碰端口，也不需要 daemon。
    """

    updated = pyqtSignal(dict)      # 每次轮询后发出状态快照
    error = pyqtSignal(str)

    def __init__(self, cfg: Config, bridge_sock: str = DEFAULT_BRIDGE_SOCK,
                 prefer: Optional[str] = None):
        super().__init__()
        self.cfg = cfg
        self.ec = EcAccess(bridge_sock=bridge_sock, prefer=prefer)
        self.available = self.ec.open()
        self.channel = self.ec.channel or "不可用"
        self.sensor = None
        self.machine = "?"
        if self.available:
            try:
                self.sensor = pick_cpu_sensor(discover_sensors(), cfg.cpu_sensor)
            except Exception as e:              # noqa: BLE001
                LOG.warning("温度传感器探测失败: %s", e)
            try:
                self.machine = product_name() or self.ec.machine_name() or "?"
            except Exception:                   # noqa: BLE001
                self.machine = self.ec.machine_name() or "?"
        self.engine = Engine(cfg, apply_cb=self._apply)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.poll)
        self._last_rpm: Optional[int] = None

    # ---- 硬件写入 ----
    def _apply(self, percent: int) -> bool:
        if not self.available:
            return False
        ok = self.ec.set_percent(percent)
        if not ok:
            self.error.emit(f"写入 {percent}% 失败（通道 {self.channel}）")
        return ok

    # ---- 温度读取（与 FS.ahk 一致：0<v<150 才算有效）----
    def read_temp(self) -> Optional[float]:
        if self.sensor is None:
            v = self.ec.cpu_temp() if self.available else None
            return float(v) if v is not None and 0 < v < 150 else None
        v = self.sensor.read()
        if v is None or not (0.0 < v < 150.0):
            return None
        return v

    # ---- 一个控制周期 ----
    def poll(self) -> None:
        temp = self.read_temp()
        try:
            self.engine.tick(temp)
        except Exception as e:                  # noqa: BLE001
            LOG.exception("控制周期异常: %s", e)
        st = self.engine.state
        st.cpu_temp = temp
        if self.available:
            rpm = self.ec.rpm()
            st.fan_rpm = rpm
            self._last_rpm = rpm
            pct = EcAccess.percent_from_rpm(rpm)
            if pct is not None:
                st.fan_percent = pct
        self.updated.emit(self.snapshot())

    def snapshot(self) -> dict:
        s = self.engine.snapshot()
        s.update({
            "channel": self.channel,
            "available": self.available,
            "machine": self.machine,
            "sensor": (getattr(self.sensor, "chip", "EC") if self.sensor else "EC"),
            "firmware": self.ec.firmware() if self.available else "",
            "fan_count": self.ec.fan_count() if self.available else None,
            "test_mode": self.ec.test_mode() if self.available else None,
            "interval": self.cfg.check_interval,
        })
        return s

    # ---- 生命周期 ----
    def start(self) -> None:
        self._timer.start(max(500, int(self.cfg.check_interval)))
        QTimer.singleShot(200, self.poll)

    def stop(self) -> None:
        self._timer.stop()

    def set_interval(self, ms: int) -> None:
        self.cfg.check_interval = ms
        if self._timer.isActive():
            self._timer.start(max(500, int(ms)))

    def release_auto(self) -> None:
        """交还 EC 自动控制。"""
        try:
            self.ec.release_auto()
        except Exception as e:                  # noqa: BLE001
            LOG.warning("交还自动控制失败: %s", e)

    def close(self) -> None:
        self.stop()
        try:
            self.ec.close()
        except Exception:                       # noqa: BLE001
            pass


# ===========================================================================
# 状态卡片
# ===========================================================================
class Card(QFrame):
    def __init__(self, label: str, obj_name: str = "cardVal"):
        super().__init__()
        self.setObjectName("card")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumHeight(84)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 12)
        lay.setSpacing(4)
        self.lbl = QLabel(label)
        self.lbl.setObjectName("cardLbl")
        self.val = QLabel("--")
        self.val.setObjectName(obj_name)
        self.val.setFont(QFont(self.val.font().family(), 22, QFont.Weight.Bold))
        self.val.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(self.lbl)
        lay.addWidget(self.val)

    def set_text(self, text: str) -> None:
        self.val.setText(text)

    def set_obj(self, name: str) -> None:
        self.val.setObjectName(name)
        self.val.style().unpolish(self.val)
        self.val.style().polish(self.val)


# ===========================================================================
# 主窗口
# ===========================================================================
class MainWindow(QMainWindow):
    def __init__(self, svc: FanService, start_hidden: bool = False):
        super().__init__()
        self.svc = svc
        self.cfg = svc.cfg
        self._loading = True
        self._level_btns: dict[int, QPushButton] = {}

        self.setWindowTitle("风扇控制")
        self.setMinimumSize(880, 520)
        self.resize(1140, 860)
        self._build_ui()
        self._load_from_config()
        self._loading = False
        self._build_tray()

        self.svc.updated.connect(self.on_status)
        self.svc.error.connect(self.on_error)
        self.svc.start()

        if start_hidden:
            self.hide()
        else:
            self.show()

    # ---------------------------------------------------------------- UI
    def _build_ui(self) -> None:
        root = QWidget()
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(16, 14, 16, 14)
        outer.setSpacing(12)

        # ---- 标题 ----
        head = QHBoxLayout()
        t = QLabel("风扇控制")
        t.setObjectName("title")
        self.lbl_chan = QLabel("● 连接中…")
        self.lbl_chan.setObjectName("sub")
        head.addWidget(t)
        head.addStretch(1)
        head.addWidget(self.lbl_chan)
        outer.addLayout(head)

        # ---- 三张状态卡片 ----
        cards = QHBoxLayout()
        cards.setSpacing(12)
        self.card_temp = Card("CPU 温度", "cardValWarm")
        self.card_mode = Card("设定档位", "cardVal")
        self.card_rpm = Card("实时转速", "cardValRpm")
        for c in (self.card_temp, self.card_mode, self.card_rpm):
            cards.addWidget(c)
        outer.addLayout(cards)

        # ---- 模式 ----
        mg = QGroupBox("模式")
        ml = QHBoxLayout(mg)
        self.rb_auto = QRadioButton("自动（温度曲线 + 智能安静）")
        self.rb_manual = QRadioButton("手动（固定档位）")
        self.bg_mode = QButtonGroup(self)
        self.bg_mode.addButton(self.rb_auto, 0)
        self.bg_mode.addButton(self.rb_manual, 1)
        self.rb_auto.setChecked(True)
        self.bg_mode.idToggled.connect(self._on_mode_changed)
        ml.addWidget(self.rb_auto)
        ml.addWidget(self.rb_manual)
        ml.addStretch(1)
        self.lbl_reason = QLabel("")
        self.lbl_reason.setObjectName("sub")
        ml.addWidget(self.lbl_reason)
        outer.addWidget(mg)

        # ---- 左右两栏 ----
        cols = QHBoxLayout()
        cols.setSpacing(12)
        # 内容放进滚动区：窗口再矮也不会把底部按钮挤出可视区
        cols_host = QWidget()
        cols_host.setLayout(cols)

        left = QVBoxLayout()
        left.setSpacing(12)
        cols.addLayout(left, 6)

        # 自动参数
        ap = QGroupBox("自动参数")
        gp = QGridLayout(ap)
        gp.setHorizontalSpacing(12)
        gp.setVerticalSpacing(8)
        gp.setColumnMinimumWidth(0, 74)
        gp.setColumnMinimumWidth(2, 74)
        gp.setColumnStretch(1, 1)
        gp.setColumnStretch(3, 1)
        self.cb_smart = QCheckBox("智能安静模式")
        gp.addWidget(self.cb_smart, 0, 0, 1, 4)
        self.sp_quiet = self._dspin(0.05, 1.00, 0.05, 2)
        self.sp_fast = self._dspin(0.05, 5.00, 0.05, 2)
        self.sp_fastdur = self._spin(10, 1800, 1, " 秒")
        gp.addWidget(QLabel("安静倍速"), 1, 0)
        gp.addWidget(self.sp_quiet, 1, 1)
        gp.addWidget(QLabel("快散倍速"), 1, 2)
        gp.addWidget(self.sp_fast, 1, 3)
        gp.addWidget(QLabel("快散时长"), 2, 0)
        gp.addWidget(self.sp_fastdur, 2, 1)
        self.sp_risewin = self._spin(10, 1800, 1, " 秒")
        gp.addWidget(QLabel("升温窗口"), 2, 2)
        gp.addWidget(self.sp_risewin, 2, 3)
        self.sp_riseth = self._dspin(1.0, 30.0, 0.5, 1)
        self.sp_symcount = self._spin(1, 40, 1, "")
        gp.addWidget(QLabel("升温阈值"), 3, 0)
        gp.addWidget(self.sp_riseth, 3, 1)
        gp.addWidget(QLabel("符号数"), 3, 2)
        gp.addWidget(self.sp_symcount, 3, 3)
        self.sp_interval = self._spin(1000, 10000, 100, " ms")
        self.sp_tol = self._spin(0, 20, 1, " %")
        gp.addWidget(QLabel("检测间隔"), 4, 0)
        gp.addWidget(self.sp_interval, 4, 1)
        gp.addWidget(QLabel("容差"), 4, 2)
        gp.addWidget(self.sp_tol, 4, 3)
        self.cb_sym = QCheckBox("启用符号飘落（本机无视觉效果，仅保存）")
        gp.addWidget(self.cb_sym, 5, 0, 1, 4)
        left.addWidget(ap)

        # 高温兜底
        sf = QGroupBox("温度安全兜底")
        gl = QGridLayout(sf)
        self.cb_safe = QCheckBox("启用")
        gl.addWidget(self.cb_safe, 0, 0, 1, 4)
        self.sp_safehigh = self._spin(40, 120, 1, " °C")
        self.sp_safelow = self._spin(30, 118, 1, " °C")
        self.sp_safespeed = self._spin(0, 100, 1, " %")
        gl.addWidget(QLabel("高温"), 1, 0)
        gl.addWidget(self.sp_safehigh, 1, 1)
        gl.addWidget(QLabel("恢复"), 1, 2)
        gl.addWidget(self.sp_safelow, 1, 3)
        gl.addWidget(QLabel("转速"), 2, 0)
        gl.addWidget(self.sp_safespeed, 2, 1)
        left.addWidget(sf)

        # 手动档位
        lv = QGroupBox("手动档位（点击即时生效）")
        ll = QHBoxLayout(lv)
        for pct in SPEED_LEVELS:
            b = QPushButton(f"{pct}%")
            b.setObjectName("lvl")
            b.clicked.connect(lambda _=False, p=pct: self._on_level(p))
            self._level_btns[pct] = b
            ll.addWidget(b)
        ll.addStretch(1)
        left.addWidget(lv)
        left.addStretch(1)

        right = QVBoxLayout()
        right.setSpacing(12)
        cols.addLayout(right, 5)

        # 温度曲线
        cg = QGroupBox("温度曲线")
        cl = QVBoxLayout(cg)
        self.tbl = QTableWidget(0, 3)
        self.tbl.setHorizontalHeaderLabels(["下限 °C", "上限 °C", "转速 %"])
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl.setEditTriggers(QAbstractItemView.EditTrigger.AllEditTriggers)
        hh = self.tbl.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.tbl.setMinimumHeight(210)
        cl.addWidget(self.tbl)
        row = QHBoxLayout()
        b_add = QPushButton("+ 添加档位")
        b_add.clicked.connect(self._add_row)
        b_del = QPushButton("删除选中")
        b_del.clicked.connect(self._del_row)
        row.addWidget(b_add)
        row.addWidget(b_del)
        row.addStretch(1)
        cl.addLayout(row)
        tip = QLabel("上限留空 = 该区间以上（通常仅最后一行留空）")
        tip.setObjectName("sub")
        cl.addWidget(tip)
        right.addWidget(cg)

        # 硬件信息
        hg = QGroupBox("硬件")
        hl = QVBoxLayout(hg)
        self.lbl_hw = QLabel("读取中…")
        self.lbl_hw.setObjectName("sub")
        self.lbl_hw.setWordWrap(True)
        hl.addWidget(self.lbl_hw)
        right.addWidget(hg)
        right.addStretch(1)

        # ---- 滚动区（承载左右两栏）----
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(cols_host)
        # ★ 关键：不设最小高度，QScrollArea 会继承内容高度(约1290)，
        #   把底部按钮顶到窗口外（实测按钮 y=1528 > 窗口高 813）
        scroll.setMinimumHeight(110)
        scroll.setSizePolicy(QSizePolicy.Policy.Expanding,
                             QSizePolicy.Policy.Expanding)
        outer.addWidget(scroll, 1)

        # ---- 底部按钮（固定在窗口底部，不参与滚动）----
        bottom = QHBoxLayout()
        b_apply = QPushButton("应用并保存")
        b_apply.setObjectName("primary")
        b_apply.clicked.connect(self._apply)
        b_auto = QPushButton("恢复自动控制")
        b_auto.clicked.connect(self._restore_auto)
        b_hide = QPushButton("隐藏到托盘")
        b_hide.clicked.connect(self.hide)
        b_quit = QPushButton("退出")
        b_quit.clicked.connect(self._quit)
        bottom.addWidget(b_apply)
        bottom.addWidget(b_auto)
        bottom.addStretch(1)
        bottom.addWidget(b_hide)
        bottom.addWidget(b_quit)
        bottom_host = QFrame()
        bottom_host.setLayout(bottom)
        bottom_host.setMinimumHeight(46)
        bottom_host.setSizePolicy(QSizePolicy.Policy.Preferred,
                                  QSizePolicy.Policy.Fixed)
        outer.addWidget(bottom_host, 0)

    def _spin(self, lo, hi, step, suffix):
        w = QSpinBox()
        w.setRange(lo, hi)
        w.setSingleStep(step)
        w.setSuffix(suffix)
        return w

    def _dspin(self, lo, hi, step, decimals):
        w = QDoubleSpinBox()
        w.setRange(lo, hi)
        w.setSingleStep(step)
        w.setDecimals(decimals)
        return w

    # ---------------------------------------------------------------- 托盘
    def _build_tray(self) -> None:
        self.tray = QSystemTrayIcon(self._make_icon(), self)
        self.tray.setToolTip("风扇控制")
        menu = QMenu()
        a_show = QAction("显示控制界面", self)
        a_show.triggered.connect(self._show_window)
        a_auto = QAction("恢复自动控制", self)
        a_auto.triggered.connect(self._restore_auto)
        a_quit = QAction("退出", self)
        a_quit.triggered.connect(self._quit)
        menu.addAction(a_show)
        menu.addAction(a_auto)
        menu.addSeparator()
        menu.addAction(a_quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray)
        self.tray.show()

    def _make_icon(self) -> QIcon:
        for p in ("/usr/share/icons/hicolor/256x256/apps/asusfan.png",
                  os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "..", "assets", "asusfan-256.png")):
            if os.path.exists(p):
                return QIcon(p)
        # 兜底：画一个简单图标
        pm = QPixmap(64, 64)
        pm.fill(QColor(0, 0, 0, 0))
        pt = QPainter(pm)
        pt.setRenderHint(QPainter.RenderHint.Antialiasing)
        pt.setBrush(QColor("#1f6feb"))
        pt.setPen(QColor("#8fd0ff"))
        pt.drawEllipse(6, 6, 52, 52)
        pt.setPen(QColor("#ffffff"))
        pt.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, "FS")
        pt.end()
        return QIcon(pm)

    def _on_tray(self, reason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger,
                      QSystemTrayIcon.ActivationReason.DoubleClick):
            self._show_window()

    def _show_window(self) -> None:
        self.show()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, ev) -> None:
        """关闭窗口 = 隐藏到托盘（控制继续运行）。"""
        if self.tray.isVisible():
            ev.ignore()
            self.hide()
            self.tray.showMessage("风扇控制", "已隐藏到托盘，控制继续运行",
                                  QSystemTrayIcon.MessageIcon.Information, 2000)
        else:
            ev.accept()

    # ---------------------------------------------------------------- 事件
    def _on_mode_changed(self, _id: int, checked: bool) -> None:
        if self._loading or not checked:
            return
        if self.rb_manual.isChecked():
            self.svc.engine.set_mode(MODE_MANUAL)
            self.svc.engine.force_apply(int(self.cfg.manual_speed))
        else:
            self.svc.engine.set_mode(MODE_AUTO)
        self._refresh_level_buttons()
        self.svc.poll()

    def _on_level(self, pct: int) -> None:
        self._loading = True
        self.rb_manual.setChecked(True)
        self._loading = False
        self.cfg.manual_speed = pct
        self.svc.engine.set_mode(MODE_MANUAL)
        self.svc.engine.set_manual_speed(pct)
        self.svc.engine.force_apply(pct)
        self._refresh_level_buttons()
        self.svc.poll()

    def _refresh_level_buttons(self) -> None:
        cur = int(self.cfg.manual_speed)
        for pct, b in self._level_btns.items():
            on = self.rb_manual.isChecked() and pct == cur
            b.setObjectName("lvlOn" if on else "lvl")
            b.style().unpolish(b)
            b.style().polish(b)

    def _add_row(self) -> None:
        rows = self._read_curve()
        last_hi = rows[-1][1] if rows else 60.0
        lo = 0 if not rows else (last_hi if last_hi and last_hi < 999 else 60)
        rows.append([lo if lo < 999 else 60, 999.0, 100])
        rows = sort_curve([CurveRow(a, b, int(c)) for a, b, c in rows])
        self._fill_curve([[r.low, r.high, r.speed] for r in rows])

    def _del_row(self) -> None:
        i = self.tbl.currentRow()
        if i < 0:
            return
        rows = self._read_curve()
        if 0 <= i < len(rows):
            rows.pop(i)
        self._fill_curve(rows)

    def _read_curve(self) -> list[list]:
        out = []
        for r in range(self.tbl.rowCount()):
            vals = []
            for c in range(3):
                it = self.tbl.item(r, c)
                txt = (it.text().strip() if it else "")
                vals.append(txt)
            lo = float(vals[0]) if vals[0] else 0.0
            hi = float(vals[1]) if vals[1] else 999.0
            sp = int(float(vals[2])) if vals[2] else 50
            out.append([lo, hi, sp])
        return out

    def _fill_curve(self, rows) -> None:
        self.tbl.setRowCount(0)
        for lo, hi, sp in rows:
            r = self.tbl.rowCount()
            self.tbl.insertRow(r)
            hs = "" if (hi is None or float(hi) >= 999) else f"{float(hi):g}"
            for c, v in enumerate((f"{float(lo):g}", hs, f"{int(sp)}")):
                self.tbl.setItem(r, c, QTableWidgetItem(v))
        self.tbl.resizeRowsToContents()

    def _load_from_config(self) -> None:
        c = self.cfg
        self.cb_smart.setChecked(bool(c.smart_quiet))
        self.sp_quiet.setValue(float(c.quiet_factor))
        self.sp_fast.setValue(float(c.fast_factor))
        self.sp_fastdur.setValue(int(c.fast_duration))
        self.sp_risewin.setValue(int(c.rise_window))
        self.sp_riseth.setValue(float(c.rise_threshold))
        self.sp_symcount.setValue(int(c.sym_count))
        self.sp_interval.setValue(int(c.check_interval))
        self.sp_tol.setValue(int(c.temp_tolerance))
        self.cb_sym.setChecked(bool(c.sym_enabled))
        self.cb_safe.setChecked(bool(c.safe_enabled))
        self.sp_safehigh.setValue(int(c.safe_high))
        self.sp_safelow.setValue(int(c.safe_low))
        self.sp_safespeed.setValue(int(c.safe_speed))
        if c.auto_mode:
            self.rb_auto.setChecked(True)
        else:
            self.rb_manual.setChecked(True)
        self._fill_curve([[r.low, r.high, r.speed] for r in c.curve])
        self._refresh_level_buttons()

    def _collect(self) -> dict:
        return {
            "auto_mode": self.rb_auto.isChecked(),
            "check_interval": int(self.sp_interval.value()),
            "tolerance": int(self.sp_tol.value()),
            "manual_speed": int(self.cfg.manual_speed),
            "smart_quiet": self.cb_smart.isChecked(),
            "quiet_factor": float(self.sp_quiet.value()),
            "fast_factor": float(self.sp_fast.value()),
            "fast_duration": int(self.sp_fastdur.value()),
            "rise_threshold": float(self.sp_riseth.value()),
            "rise_window": int(self.sp_risewin.value()),
            "sym_enabled": self.cb_sym.isChecked(),
            "sym_count": int(self.sp_symcount.value()),
            "safe_enabled": self.cb_safe.isChecked(),
            "safe_high": int(self.sp_safehigh.value()),
            "safe_low": int(self.sp_safelow.value()),
            "safe_speed": int(self.sp_safespeed.value()),
            "curve": self._read_curve(),
        }

    def _apply(self) -> None:
        d = self._collect()
        c = self.cfg
        c.auto_mode = bool(d["auto_mode"])
        c.check_interval = max(1000, int(d["check_interval"]))
        c.temp_tolerance = max(0, int(d["tolerance"]))
        c.manual_speed = max(0, min(100, int(d["manual_speed"])))
        c.smart_quiet = bool(d["smart_quiet"])
        c.quiet_factor = float(d["quiet_factor"])
        c.fast_factor = float(d["fast_factor"])
        c.fast_duration = max(10, min(1800, int(d["fast_duration"])))
        c.rise_threshold = max(1.0, min(30.0, float(d["rise_threshold"])))
        c.rise_window = max(10, min(1800, int(d["rise_window"])))
        c.sym_enabled = bool(d["sym_enabled"])
        c.sym_count = max(1, min(40, int(d["sym_count"])))
        c.safe_enabled = bool(d["safe_enabled"])
        c.safe_high = max(40, min(120, int(d["safe_high"])))
        c.safe_low = max(30, min(c.safe_high - 2, int(d["safe_low"])))
        c.safe_speed = max(0, min(100, int(d["safe_speed"])))
        c.curve = sort_curve([CurveRow(float(a), float(b), int(s))
                              for a, b, s in d["curve"]])
        self.svc.set_interval(c.check_interval)
        # 保存到配置文件。
        # 注意 c.path 必须在 fallback 之后复原，否则一旦回退过一次，
        # 之后所有保存都会静默写进用户目录，而启动时读的是系统配置，
        # 表现出来就是「保存没提示，重启又变回去」。
        original_path = c.path
        try:
            c.save()
            saved = c.path
        except OSError as e:
            try:
                os.makedirs(os.path.dirname(USER_CONFIG), exist_ok=True)
                c.path = USER_CONFIG
                c.save()
                saved = USER_CONFIG
                QMessageBox.information(
                    self, "已保存到用户目录",
                    f"{original_path} 不可写：\n{e}\n\n"
                    f"已改存到：\n{USER_CONFIG}\n\n"
                    "注意：下次启动会优先读取系统配置，这份改动可能不生效。\n"
                    "建议修复权限：sudo chown $USER /etc/asusfan/config.ini")
            except OSError as e2:
                saved = None
                QMessageBox.warning(self, "保存失败",
                                    f"无法写入 {original_path}：\n{e}\n{e2}\n\n"
                                    "（参数已在本次运行中生效）")
            finally:
                c.path = original_path      # ★ 关键：复原，下次仍先试系统配置
        self._fill_curve([[r.low, r.high, r.speed] for r in c.curve])
        self.svc.engine.cfg = c
        if c.auto_mode:
            self.svc.engine.set_mode(MODE_AUTO)
            self.svc.engine.state.last_applied = -1
        else:
            self.svc.engine.set_mode(MODE_MANUAL)
            self.svc.engine.set_manual_speed(c.manual_speed)
            self.svc.engine.force_apply(c.manual_speed)
        self.svc.poll()
        if saved:
            self.tray.showMessage("风扇控制", f"已保存到 {saved}",
                                  QSystemTrayIcon.MessageIcon.Information, 2500)

    def _restore_auto(self) -> None:
        self.svc.release_auto()
        self._loading = True
        self.rb_auto.setChecked(True)
        self._loading = False
        self.svc.engine.set_mode(MODE_AUTO)
        self.svc.engine.state.last_applied = -1
        self._refresh_level_buttons()
        self.svc.poll()

    def _quit(self) -> None:
        try:
            self.svc.release_auto()
        finally:
            self.svc.close()
            QApplication.quit()

    # ---------------------------------------------------------------- 状态刷新
    def on_status(self, s: dict) -> None:
        if not s.get("available"):
            self.lbl_chan.setText(f"● 硬件不可用（{s.get('channel')}）")
        else:
            self.lbl_chan.setText(
                f"● {s.get('channel')}  ·  EC {s.get('firmware')}  ·  "
                f"风扇 {s.get('fan_count')}  ·  test mode {s.get('test_mode')}")

        t = s.get("cpu_temp")
        self.card_temp.set_text("--" if t is None else f"{t:.0f}°C")

        mode = s.get("mode")
        if mode == MODE_MANUAL:
            self.card_mode.set_obj("cardVal")
            self.card_mode.set_text(f"手动 {int(self.cfg.manual_speed)}%")
        elif s.get("guard_active"):
            self.card_mode.set_obj("cardValWarm")
            self.card_mode.set_text(f"兜底 {int(self.cfg.safe_speed)}%")
        else:
            self.card_mode.set_obj("cardVal")
            tag = "快散" if s.get("fast_active") else "安静"
            la = s.get("last_applied")
            self.card_mode.set_text(f"{tag} " + ("--" if la in (None, -1) else f"{la}%"))

        rpm = s.get("fan_rpm")
        if rpm is not None:
            self.card_rpm.set_text(f"{rpm} RPM")
        else:
            pct = s.get("fan_percent")
            self.card_rpm.set_text("--" if pct is None else f"{pct}%")

        self.lbl_reason.setText(s.get("reason") or "")
        self.lbl_hw.setText(
            f"机型: {s.get('machine')}<br>"
            f"通道: {s.get('channel')}（底层寄存器直读）<br>"
            f"CPU 温度源: {s.get('sensor')}  ·  配置: {self.cfg.path}<br>"
            f"EC 固件: {s.get('firmware')}  ·  风扇数: {s.get('fan_count')}<br>"
            f"轮询: {s.get('poll_count')} 次  ·  运行 {s.get('uptime')}s")

    def on_error(self, msg: str) -> None:
        LOG.error(msg)


# ===========================================================================
def _single_instance(show_only: bool) -> bool:
    """返回 True 表示已有实例（已通知它显示窗口）。"""
    sock = QLocalSocket()
    sock.connectToServer(SINGLE_KEY)
    if sock.waitForConnected(120):
        sock.write(b"show\n")
        sock.flush()
        sock.waitForBytesWritten(120)
        sock.disconnectFromServer()
        return True
    return False


def _serve_single(app: QApplication, win_holder: dict) -> QLocalServer:
    QLocalServer.removeServer(SINGLE_KEY)
    srv = QLocalServer()
    srv.listen(SINGLE_KEY)

    def on_conn():
        c = srv.nextPendingConnection()
        if c:
            c.waitForReadyRead(200)
            w = win_holder.get("win")
            if w is not None:
                w._show_window()

    srv.newConnection.connect(on_conn)
    return srv


def main() -> int:
    ap = argparse.ArgumentParser(description="风扇控制（PyQt6 桌面界面）")
    ap.add_argument("--tray", action="store_true", help="启动后最小化到托盘")
    ap.add_argument("--config", default=None, help=f"配置文件（默认 {CONFIG_PATH}）")
    ap.add_argument("--bridge-sock", default=DEFAULT_BRIDGE_SOCK)
    ap.add_argument("--direct", action="store_true",
                    help="强制直接端口 I/O（需要 root 或 CAP_SYS_RAWIO）")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if a.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%F %T")

    app = QApplication(sys.argv)
    app.setApplicationName("asusfan")
    app.setDesktopFileName("asusfan")
    app.setQuitOnLastWindowClosed(False)        # 关窗不退出（托盘常驻）
    app.setStyleSheet(QSS)

    if _single_instance(show_only=True) and not a.tray:
        print("已有实例在运行，已唤起它的窗口")
        return 0

    # 优先用系统配置（内含从 FS.ahk 导入的曲线等）；不存在才退回用户目录
    path = a.config or (CONFIG_PATH if os.path.exists(CONFIG_PATH) else USER_CONFIG)
    cfg = load_config(path, create_if_missing=True)

    prefer = "direct" if a.direct else None
    svc = FanService(cfg, bridge_sock=a.bridge_sock, prefer=prefer)
    if not svc.available:
        QMessageBox.critical(
            None, "无法访问硬件",
            f"{svc.ec.last_error}\n\n"
            "可行的解决方式（任选其一）：\n"
            "  1) 启动 ec-bridge 服务（推荐，免 root）\n"
            "       sudo systemctl start ec-bridge\n"
            "  2) 以 root 运行本界面并加 --direct\n"
            "       sudo FS --direct")
        return 3

    # ---- 上一次异常退出可能留下 test mode，风扇会卡在最后的 PWM 上 ----
    # （GUI 被 kill / Ctrl+C / 会话结束时 _quit() 不会被调用）
    if svc.available and svc.ec.test_mode():
        LOG.warning("检测到残留的手动模式（test mode=1），先交还 EC 自动控制")
        svc.release_auto()

    # ---- 注册异常退出清理：kill / Ctrl+C / 终端关闭时也要释放 ----
    def _emergency_release(*_args):
        try:
            svc.release_auto()
        except Exception:                       # noqa: BLE001
            pass

    for _sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(_sig, lambda *_a: (_emergency_release(), app.quit()))
        except (ValueError, OSError):
            pass
    atexit.register(_emergency_release)

    holder: dict = {}
    srv = _serve_single(app, holder)            # noqa: F841
    win = MainWindow(svc, start_hidden=a.tray)
    holder["win"] = win

    if not a.tray:
        win.show()
    if not QSystemTrayIcon.isSystemTrayAvailable():
        LOG.warning("系统托盘不可用，关闭窗口将直接退出")
        app.setQuitOnLastWindowClosed(True)

    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
