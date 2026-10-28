#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
asusfan.daemon — 常驻控制服务 + 图形界面

架构（对应 Windows 版的 AutoHotkey 全局脚本）
    asusfan-daemon   →  以 root 常驻，持有硬件；提供 Unix socket API + 状态
    asusfan-gui      →  普通用户运行的控制窗口，通过 socket 读写参数、看状态
    也支持 --single   单进程模式：GUI 自己以 root 跑（相当于 Windows 版的行为）

轮询循环严格对齐 FS.ahk 的 PollTemp()：
    读 CPU 温度 → 读风扇百分比 → 仅当"自动模式"且温度有效时才计算/下发
    （手动模式只在切换那一刻写一次，不会每轮重复写）
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import socket
import sys
import threading
import time
from typing import Optional

from . import engine as E
from .hw import build_backend, discover_sensors, pick_cpu_sensor, product_name

LOG = logging.getLogger("asusfan.daemon")
DEFAULT_SOCKET = "/run/asusfan.sock"
DEFAULT_CONFIG = "/etc/asusfan/config.ini"


class Controller:
    """把 Engine、HAL、配置串起来。"""

    def __init__(self, cfg: E.Config):
        self.cfg = cfg
        self.engine = E.Engine(cfg, apply_cb=self._apply)
        self.sensors = discover_sensors()
        self.cpu_sensor = pick_cpu_sensor(self.sensors, cfg.cpu_sensor)
        self.det = build_backend(cfg.backend_order, {
            "ec_io": cfg.ec_io or None,
            "acpi_call_aml": cfg.acpi_call_aml or None,
        })
        self.backend = self.det.backend
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.machine = product_name()
        LOG.info("机型: %s", self.machine)
        LOG.info("CPU 温度源: %s (%s)", getattr(self.cpu_sensor, "path", "无"),
                 getattr(self.cpu_sensor, "chip", "-"))
        LOG.info("风扇后端: %s | %s", self.backend.name, self.backend.note or self.backend.source)

    # -- 硬件读写 -----------------------------------------------------------
    def read_temp(self) -> Optional[float]:
        """读取 CPU 温度。与 FS.ahk 的 GetCpuTemp 一致：只有 0 < v < 150 才算有效，
        否则视为"读不到"（不更新上次值、不控制风扇）。"""
        if not self.cpu_sensor:
            return None
        v = self.cpu_sensor.read()
        if v is None or not (0.0 < v < 150.0):
            return None
        return v

    def _apply(self, percent: int) -> bool:
        ok = self.backend.write_percent(percent)
        if not ok:
            LOG.error("写入风扇 %d%% 失败（后端 %s）", percent, self.backend.name)
        return ok

    # -- 控制循环 -----------------------------------------------------------
    def run(self) -> None:
        LOG.info("控制循环启动，间隔 %dms", self.cfg.check_interval)
        while not self.stop.is_set():
            t0 = time.monotonic()
            try:
                self.poll_once()
            except Exception:                                   # noqa: BLE001
                LOG.exception("控制循环异常（已忽略）")
            elapsed = time.monotonic() - t0
            self.stop.wait(max(0.05, self.cfg.check_interval / 1000.0 - elapsed))

    def poll_once(self) -> None:
        with self.lock:
            temp = self.read_temp()
            st = self.engine.state
            st.fan_percent = self.backend.read_percent()
            st.fan_rpm = self.backend.read_rpm()
            if temp is not None:
                # 自动模式才逐轮决策（与 FS.ahk 的 if (g_AutoMode && temp != -1) 一致）
                if st.mode == E.MODE_AUTO:
                    self.engine.tick(temp)

    # -- 对外 API -----------------------------------------------------------
    def status(self) -> dict:
        with self.lock:
            snap = self.engine.snapshot()
            snap["fan_backend"] = self.backend.describe()
            # ec-bridge 后端能直接读真实转速
            try:
                if hasattr(self.backend, "read_rpm"):
                    snap["fan_rpm"] = self.backend.read_rpm()
            except Exception:                   # noqa: BLE001
                pass
            snap["tried_backends"] = self.det.tried
            snap["machine"] = self.machine
            snap["cpu_sensor"] = getattr(self.cpu_sensor, "path", None)
            snap["cpu_chip"] = getattr(self.cpu_sensor, "chip", None)
            snap["version"] = VERSION
            snap["sensors"] = [
                {"path": s.path, "chip": s.chip, "label": s.label, "kind": s.kind,
                 "value": s.read()}
                for s in self.sensors
            ]
            return snap

    def handle(self, cmd: str, args: dict) -> dict:
        with self.lock:
            st = self.engine.state
            if cmd == "status":
                return self.status()

            if cmd == "set_mode":
                mode = args.get("mode", "auto")
                self.engine.set_mode(mode)
                self.cfg.auto_mode = (mode != "manual")
                if mode == "manual":
                    # 忠于 FS.ahk：切到手动本身不下发转速，风扇保持当前值，
                    # 直到用户点某个手动档位或按下快捷键（ManualSet 才会写）。
                    self.engine.state.last_applied = -1
                else:
                    self.poll_once()
                self.cfg.save()
                return {"ok": True, "status": self.status()}

            if cmd == "set_speed":
                speed = int(args.get("speed", 45))
                self.engine.set_manual_speed(speed)
                self.cfg.auto_mode = False
                self.engine.force_apply(speed)
                self.cfg.save()
                return {"ok": True, "status": self.status()}

            if cmd == "set_config":
                new = args.get("config") or {}
                self.apply_config(new)
                return {"ok": True, "status": self.status()}

            if cmd == "set_curve":
                rows = args.get("curve") or []
                self.cfg.curve = E.sort_curve([
                    E.CurveRow(float(r[0]), float(r[1] if r[1] not in (None, "") else 999),
                               int(r[2])) for r in rows if r and len(r) >= 3])
                self.cfg.save()
                return {"ok": True, "status": self.status()}

            if cmd == "apply_now":
                self.engine.state.last_applied = -1
                self.poll_once()
                return {"ok": True, "status": self.status()}

            if cmd == "reload":
                self.reload()
                return {"ok": True, "status": self.status()}

            if cmd == "restore_auto":
                ok = self.backend.set_auto()
                self.engine.state.last_applied = -1
                return {"ok": ok, "status": self.status()}

            if cmd == "test_backend":
                pct = int(args.get("percent", 40))
                before = self.backend.read_percent()
                ok = self.backend.write_percent(pct)
                time.sleep(0.6)
                after = self.backend.read_percent()
                self.backend.set_auto()
                self.engine.state.last_applied = -1
                return {"ok": ok, "before": before, "after": after,
                        "backend": self.backend.describe()}

            if cmd == "quit":
                self.stop.set()
                return {"ok": True}

            return {"error": f"未知命令 {cmd}"}

    def apply_config(self, new: dict) -> None:
        """接收 GUI 提交的参数字典（键名与 FS.ahk 的 UI 字段一致）。"""
        c = self.cfg
        c.auto_mode = bool(new.get("auto_mode", c.auto_mode))
        c.check_interval = max(1000, int(new.get("check_interval", c.check_interval)))
        c.temp_tolerance = max(0, int(new.get("tolerance", c.temp_tolerance)))
        c.manual_speed = max(0, min(100, int(new.get("manual_speed", c.manual_speed))))
        c.smart_quiet = bool(new.get("smart_quiet", c.smart_quiet))
        c.quiet_factor = max(E.QUIET_FACTOR_MIN, min(E.QUIET_FACTOR_MAX,
                                                    float(new.get("quiet_factor", c.quiet_factor))))
        c.fast_factor = max(E.FAST_FACTOR_MIN, min(E.FAST_FACTOR_MAX,
                                                   float(new.get("fast_factor", c.fast_factor))))
        c.fast_duration = max(10, min(1800, int(new.get("fast_duration", c.fast_duration))))
        c.rise_threshold = max(1, min(30, int(new.get("rise_threshold", c.rise_threshold))))
        c.rise_window = max(10, min(1800, int(new.get("rise_window", c.rise_window))))
        c.sym_enabled = bool(new.get("sym_enabled", c.sym_enabled))
        c.sym_count = max(1, min(40, int(new.get("sym_count", c.sym_count))))
        c.safe_enabled = bool(new.get("safe_enabled", c.safe_enabled))
        c.safe_high = max(40, min(120, int(new.get("safe_high", c.safe_high))))
        c.safe_low = max(30, min(c.safe_high - 2, int(new.get("safe_low", c.safe_low))))
        c.safe_speed = max(0, min(100, int(new.get("safe_speed", c.safe_speed))))
        if c.safe_low >= c.safe_high - 1:
            c.safe_low = max(30, c.safe_high - 2)
        if "curve" in new and new["curve"]:
            c.curve = E.sort_curve([E.CurveRow(float(a), float(b if b not in (None, "") else 999),
                                               int(s)) for a, b, s in new["curve"]])
        c.save()
        # 让轮询循环用新间隔
        self.engine.state.last_applied = -1
        if c.auto_mode:
            self.engine.set_mode("auto")
            self.poll_once()
        else:
            self.engine.set_manual_speed(c.manual_speed)
            self.engine.force_apply(c.manual_speed)

    def reload(self) -> None:
        new = E.load_config(self.cfg.path, create_if_missing=False)
        new.path = self.cfg.path
        self.cfg = new
        self.engine.cfg = new
        self.engine.state.last_applied = -1
        LOG.info("配置已重载: %s", self.cfg.path)


# ---------------------------------------------------------------------------
# socket 服务
# ---------------------------------------------------------------------------
class SocketServer(threading.Thread):
    daemon = True

    def __init__(self, path: str, ctrl: Controller):
        super().__init__(name="socket")
        self.path = path
        self.ctrl = ctrl
        self.sock: Optional[socket.socket] = None

    def run(self) -> None:
        try:
            if os.path.exists(self.path):
                os.unlink(self.path)
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.bind(self.path)
            os.chmod(self.path, 0o666)
            self.sock.listen(16)
        except OSError as e:
            LOG.error("无法监听 %s: %s", self.path, e)
            return
        LOG.info("控制 socket: %s", self.path)
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        with conn:
            try:
                f = conn.makefile("rwb")
                line = f.readline()
                if not line:
                    return
                req = json.loads(line.decode() or "{}")
                resp = self.ctrl.handle(req.get("cmd", "status"), req.get("args") or {})
                f.write((json.dumps(resp, ensure_ascii=False) + "\n").encode())
                f.flush()
            except Exception as e:                              # noqa: BLE001
                LOG.debug("请求处理失败: %s", e)
                try:
                    conn.sendall((json.dumps({"error": str(e)}) + "\n").encode())
                except OSError:
                    pass


def rpc(path: str, cmd: str, **args) -> dict:
    """客户端调用。"""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(10)
            s.connect(path)
            s.sendall((json.dumps({"cmd": cmd, "args": args}) + "\n").encode())
            data = b""
            while not data.endswith(b"\n"):
                chunk = s.recv(1 << 20)
                if not chunk:
                    break
                data += chunk
        return json.loads(data.decode() or "{}")
    except OSError as e:
        return {"error": f"无法连接守护进程 {path}: {e}"}


VERSION = "1.0.0"


def run_daemon(cfg_path: str, sock_path: str, interval_override: Optional[int] = None) -> int:
    cfg = E.load_config(cfg_path)
    if interval_override:
        cfg.check_interval = interval_override
    ctrl = Controller(cfg)
    if ctrl.cpu_sensor is None:
        LOG.error("找不到任何温度传感器，无法控制")
        return 2

    srv = SocketServer(sock_path, ctrl)
    srv.start()

    def on_signal(_s, _f):
        LOG.info("收到退出信号")
        ctrl.stop.set()
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    thread = threading.Thread(target=ctrl.run, name="loop", daemon=True)
    thread.start()
    try:
        while not ctrl.stop.is_set():
            time.sleep(0.2)
    finally:
        ctrl.stop.set()
        thread.join(timeout=3)
        try:
            ctrl.backend.set_auto()
            LOG.info("已交还 BIOS/EC 自动控制")
        except Exception:                                       # noqa: BLE001
            LOG.exception("恢复自动控制失败")
        if os.path.exists(sock_path):
            os.unlink(sock_path)
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="asusfan 控制服务")
    ap.add_argument("-c", "--config", default=DEFAULT_CONFIG)
    ap.add_argument("-s", "--socket", default=DEFAULT_SOCKET)
    ap.add_argument("-i", "--interval", type=int, default=None, help="覆盖检测间隔(ms)")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--gui", action="store_true", help="启动图形窗口（等价于 asusfan-gui）")
    ap.add_argument("--probe", action="store_true", help="只打印硬件探测结果")
    args = ap.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%F %T")

    if args.probe:
        cfg = E.load_config(args.config)
        ctrl = Controller(cfg)
        print(json.dumps({"machine": ctrl.machine,
                          "cpu_sensor": getattr(ctrl.cpu_sensor, "path", None),
                          "backend": ctrl.backend.describe(),
                          "tried": ctrl.det.tried,
                          "config": cfg.path}, ensure_ascii=False, indent=2))
        return 0

    if args.gui:
        from .gui import run_gui
        return run_gui(args.config, args.socket)

    if os.geteuid() != 0:
        print("需要 root（读 EC / 写风扇）。请用 sudo 运行，或使用 asusfan-gui 由它负责提权。",
              file=sys.stderr)
        return 1
    return run_daemon(args.config, args.socket, args.interval)


if __name__ == "__main__":
    sys.exit(main())
