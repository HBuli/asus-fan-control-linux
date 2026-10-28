#!/usr/bin/env bash
# install.sh — 安装 asusfanctl 到系统目录
# 用法: sudo bash install.sh [--enable]
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
[ "$(id -u)" = 0 ] || { echo "请用 root 运行: sudo bash install.sh"; exit 1; }

echo "==> 安装文件"
install -d /etc/asusfanctl /usr/local/bin
install -m644 "$HERE/config.ini"            /etc/asusfanctl/config.ini
install -m755 "$HERE/asusfanctl.py"         /usr/local/bin/asusfanctl.py
install -m755 "$HERE/asusfanctl"            /usr/local/bin/asusfanctl
install -m644 "$HERE/systemd/asusfanctl.service" /etc/systemd/system/asusfanctl.service
install -m644 "$HERE/systemd/modules-load.d-asusfanctl.conf" /etc/modules-load.d/asusfanctl.conf
install -m644 "$HERE/systemd/modprobe.d-asusfanctl.conf"     /etc/modprobe.d/asusfanctl.conf

echo "==> 语法检查"
python3 -m py_compile /usr/local/bin/asusfanctl.py && echo "  OK"

echo "==> 重载 systemd"
systemctl daemon-reload

if [ "${1:-}" = "--enable" ]; then
  echo "==> 启用并启动（先以只读监视模式跑，确认日志无误后再改配置写风扇）"
  systemctl enable --now asusfanctl.service
  sleep 2
  systemctl --no-pager status asusfanctl.service || true
  echo
  echo "查看日志: journalctl -u asusfanctl -f"
else
  echo "未启用服务。确认后端可用后执行:"
  echo "  systemctl enable --now asusfanctl"
fi

cat <<'EOF'

下一步（重要）
  1. 挂载 debugfs 并确认 WMI DEVS 可用:
       mountpoint -q /sys/kernel/debug || mount -t debugfs none /sys/kernel/debug
       asusfanctl -c /etc/asusfanctl/config.ini probe
  2. 若 probe 显示 backend=wmi-debugfs，再打开 [Fallback] enabled = true 并调好曲线。
  3. 回退到"不控制": asusfanctl mode off
     （进程退出时会自动交还 BIOS 自动控制）
EOF
