#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
asusfan.cli — 命令行入口

  asusfan-gui                 打开图形控制窗口（自动拉起守护进程）
  asusfan-gui --web           强制用本地网页界面（不需要 python-tk）
  asusfan-daemon              以 root 常驻，提供控制服务
  asusfan status              打印状态（JSON）
  asusfan auto|manual [N]     切换自动 / 手动（可带转速）
  asusfan level 30|45|60|80|100
  asusfan probe               硬件探测
  asusfan install / uninstall 安装 / 卸载到系统
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
from typing import Optional

from . import hw
from .daemon import DEFAULT_CONFIG, DEFAULT_SOCKET, VERSION, main as daemon_main, rpc

LOG = logging.getLogger("asusfan.cli")


def cmd_probe(args) -> int:
    det = hw.build_backend("auto")
    print(f"机型        : {hw.product_name()}")
    print(f"选中后端    : {det.backend.name}  ({det.backend.note or det.backend.source})")
    print(f"可写        : {det.backend.writable}")
    print("探测过程    :")
    for t in det.tried:
        mark = "✓" if t.get("writable") else "✗"
        print(f"  {mark} {t['backend']:8} {t['source']}  {t.get('note', '')}")
    s = hw.pick_cpu_sensor(hw.discover_sensors())
    print(f"CPU 温度源  : {getattr(s, 'path', None)} ({getattr(s, 'chip', '-')})")
    if det.backend.name == "none":
        print("\n没有可写后端。常见原因：")
        print("  * 需要 root：sudo modprobe ec_sys write_support=1")
        print("  * 该机型的 DSDT 里没有可识别的风扇方法（可提 issue 附上 asusfan probe 输出）")
    return 0


def cmd_install(args) -> int:
    if os.geteuid() != 0:
        print("请用 sudo 运行: sudo asusfan install", file=sys.stderr)
        return 1
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    py = sys.executable or "/usr/bin/python3"
    dst = "/usr/local/lib/asusfan"
    os.makedirs(dst, exist_ok=True)
    shutil.rmtree(os.path.join(dst, "asusfan"), ignore_errors=True)
    shutil.copytree(os.path.join(here, "asusfan"), os.path.join(dst, "asusfan"),
                    ignore=shutil.ignore_patterns("__pycache__"))
    assets_src = os.path.join(here, "assets")
    if os.path.isdir(assets_src):
        shutil.copytree(assets_src, os.path.join(dst, "assets"), dirs_exist_ok=True)

    os.makedirs("/etc/asusfan", exist_ok=True)
    if not os.path.exists(DEFAULT_CONFIG):
        from . import engine as E
        cfg = E.Config(path=DEFAULT_CONFIG)
        cfg.curve = E._default_curve()
        cfg.save()
        print(f"已生成默认配置 {DEFAULT_CONFIG}")

    wrappers = {
        "asusfan": f'#!/bin/sh\nexec {py} -c "import sys;sys.path.insert(0,\'{dst}\');from asusfan.cli import main;sys.exit(main())" "$@"\n',
        "asusfan-daemon": f'#!/bin/sh\nexec {py} -c "import sys;sys.path.insert(0,\'{dst}\');from asusfan.daemon import main;sys.exit(main())" "$@"\n',
        "asusfan-gui": f'#!/bin/sh\nexec {py} -c "import sys;sys.path.insert(0,\'{dst}\');from asusfan.gui import main;sys.exit(main())" "$@"\n',
    }
    for name, body in wrappers.items():
        p = f"/usr/local/bin/{name}"
        with open(p, "w") as f:
            f.write(body)
        os.chmod(p, 0o755)
        print(f"已安装 {p}")

    unit = os.path.join(here, "systemd", "asusfan.service")
    if os.path.exists(unit):
        shutil.copy2(unit, "/etc/systemd/system/asusfan.service")
        modload = os.path.join(here, "systemd", "modules-load.conf")
        if os.path.exists(modload):
            shutil.copy2(modload, "/etc/modules-load.d/asusfan.conf")
        subprocess.run(["systemctl", "daemon-reload"], check=False)
        print("已安装 systemd 单元 /etc/systemd/system/asusfan.service")
        print("启用: systemctl enable --now asusfan")
    desktop = os.path.join(here, "systemd", "asusfan.desktop")
    if os.path.exists(desktop):
        os.makedirs("/usr/share/applications", exist_ok=True)
        shutil.copy2(desktop, "/usr/share/applications/asusfan.desktop")
        print("已安装桌面入口 asusfan.desktop")
    print("\n完成。运行 `asusfan probe` 看后端，`asusfan-gui` 打开窗口。")
    return 0


def cmd_uninstall(args) -> int:
    if os.geteuid() != 0:
        print("请用 sudo 运行", file=sys.stderr)
        return 1
    subprocess.run(["systemctl", "disable", "--now", "asusfan"], check=False)
    for p in ("/usr/local/bin/asusfan", "/usr/local/bin/asusfan-daemon", "/usr/local/bin/asusfan-gui",
              "/etc/systemd/system/asusfan.service", "/etc/modules-load.d/asusfan.conf",
              "/usr/share/applications/asusfan.desktop"):
        try:
            os.unlink(p)
            print("已删除", p)
        except FileNotFoundError:
            pass
    shutil.rmtree("/usr/local/lib/asusfan", ignore_errors=True)
    subprocess.run(["systemctl", "daemon-reload"], check=False)
    print("保留 /etc/asusfan/config.ini 以便重装后沿用。")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)-7s %(message)s")

    if argv and argv[0] == "daemon":
        return daemon_main(argv[1:])
    if argv and argv[0] == "gui":
        from .gui import run_gui
        return run_gui(DEFAULT_CONFIG, DEFAULT_SOCKET)
    if argv and argv[0] == "--version":
        print(VERSION)
        return 0

    ap = argparse.ArgumentParser(prog="asusfan", description=f"华硕笔记本风扇控制 v{VERSION}")
    ap.add_argument("-s", "--socket", default=DEFAULT_SOCKET)
    ap.add_argument("-c", "--config", default=DEFAULT_CONFIG)
    sub = ap.add_subparsers(dest="cmd")

    sub.add_parser("status", help="打印状态 JSON")
    sub.add_parser("probe", help="硬件探测")
    p_a = sub.add_parser("auto", help="切换到自动温控")
    p_m = sub.add_parser("manual", help="切换到手动模式")
    p_m.add_argument("speed", nargs="?", type=int, default=None)
    p_l = sub.add_parser("level", help="手动档位")
    p_l.add_argument("value", type=int, choices=[30, 45, 60, 80, 100])
    sub.add_parser("restore", help="立即交还 BIOS/EC 自动控制")
    sub.add_parser("reload", help="让守护进程重载配置")
    sub.add_parser("install", help="安装到系统（需 root）")
    sub.add_parser("uninstall", help="从系统卸载（需 root）")

    args = ap.parse_args(argv)

    if args.cmd == "probe":
        return cmd_probe(args)
    if args.cmd == "install":
        return cmd_install(args)
    if args.cmd == "uninstall":
        return cmd_uninstall(args)
    if args.cmd in ("auto", "manual", "level", "restore", "reload", "status", None):
        if args.cmd == "auto":
            res = rpc(args.socket, "set_mode", mode="auto")
        elif args.cmd == "manual":
            res = (rpc(args.socket, "set_speed", speed=args.speed) if args.speed is not None
                   else rpc(args.socket, "set_mode", mode="manual"))
        elif args.cmd == "level":
            res = rpc(args.socket, "set_speed", speed=args.value)
        elif args.cmd == "restore":
            res = rpc(args.socket, "restore_auto")
        elif args.cmd == "reload":
            res = rpc(args.socket, "reload")
        else:
            res = rpc(args.socket, "status")
        st = res.pop("status", None)
        print(json.dumps(st or res, ensure_ascii=False, indent=2))
        return 0 if "error" not in res else 1
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
