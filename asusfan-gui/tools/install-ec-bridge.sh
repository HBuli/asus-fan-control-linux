#!/usr/bin/env bash
# install-ec-bridge.sh — 一次性安装 EC 桥接服务
#
#   sudo bash install-ec-bridge.sh           安装并启动
#   sudo bash install-ec-bridge.sh --uninstall  卸载
#
# 安装后：
#   * EC 桥接服务常驻（systemd 托管，开机自启）
#   * socket /run/ecbridge.sock 权限 0666
#   * 之后**任何本地程序都不再需要 sudo** 就能读写 EC / 控制风扇
#
# 自检（安装完可以跑）：
#   python3 ec_bridge.py --call '{"cmd":"status"}'
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
BIN="/usr/local/bin/ec_bridge.py"
UNIT="/etc/systemd/system/ec-bridge.service"
SOCK="/run/ecbridge.sock"
PY="$(command -v python3)"

c_ok()   { printf '\033[32m%s\033[0m\n' "$*"; }
c_info() { printf '\033[36m==> %s\033[0m\n' "$*"; }
c_err()  { printf '\033[31m%s\033[0m\n' "$*" >&2; }

[ "$(id -u)" = 0 ] || { c_err "需要 root：sudo bash install-ec-bridge.sh"; exit 1; }

# ---------------------------------------------------------------------------
if [ "${1:-}" = "--uninstall" ]; then
    c_info "卸载 EC 桥接服务"
    systemctl disable --now ec-bridge 2>/dev/null || true
    rm -f "$UNIT" "$BIN" "$SOCK"
    systemctl daemon-reload 2>/dev/null || true
    c_ok "已卸载（ec_sys 模块保持加载，不影响已装的 asusfan）"
    exit 0
fi

c_info "安装 EC 桥接服务"
install -m 755 "$HERE/ec_bridge.py" "$BIN"
# 同时复制依赖模块（ec_port2 等），供 bridge 导入
for f in ec_port2.py ec_write_test.py; do
    [ -f "$HERE/$f" ] && install -m 644 "$HERE/$f" "$(dirname "$BIN")/$f"
done

cat > "$UNIT" <<EOF
[Unit]
Description=EC bridge service (root port I/O over unix socket)
After=multi-user.target
ConditionPathExists=/dev/port

[Service]
Type=simple
ExecStartPre=-/sbin/modprobe ec_sys write_support=1
ExecStart=$PY $BIN --socket $SOCK
Restart=on-failure
RestartSec=3
# 端口 I/O 需要完整权限，不做过度收紧
ProtectSystem=no
ProtectHome=no
PrivateTmp=no

[Install]
WantedBy=multi-user.target
EOF

c_info "启动服务"
systemctl daemon-reload
systemctl enable --now ec-bridge
sleep 1.5
systemctl --no-pager --full status ec-bridge 2>&1 | head -12 | sed 's/^/    /' || true

[ -S "$SOCK" ] && c_ok "socket 已就绪: $SOCK （权限 $(stat -c %a "$SOCK")）" \
                || c_err "socket 未创建，请查看 journalctl -u ec-bridge"

cat <<EOF

$(c_ok "安装完成 —— 以后不需要 sudo 了")

  自检（普通用户即可）:
    python3 $BIN --call '{"cmd":"status"}'
    python3 $BIN --call '{"cmd":"read_ec","addr":"0x40"}'
    python3 $BIN --call '{"cmd":"dump_ec"}'

  控制风扇:
    python3 $BIN --call '{"cmd":"testmode","on":true}'
    python3 $BIN --call '{"cmd":"pwm","duty":120}'
    python3 $BIN --call '{"cmd":"testmode","on":false}'

  服务管理:
    systemctl status ec-bridge
    systemctl restart ec-bridge
    sudo bash $0 --uninstall
EOF
