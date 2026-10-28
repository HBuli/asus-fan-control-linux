#!/usr/bin/env bash
# ============================================================================
#  asusfan 一键安装脚本（适用于大多数 Linux 发行版）
#
#  用法:
#     sudo bash install.sh              安装
#     sudo bash install.sh --autostart  安装并开机自启守护进程
#     sudo bash install.sh --uninstall  卸载
#     sudo bash install.sh --tz         用 pacman 安装 python-tk（可选的原生窗口）
#
#  安装内容:
#     /usr/local/lib/asusfan/           Python 包
#     /usr/local/bin/asusfan            命令行
#     /usr/local/bin/asusfan-daemon     常驻服务（root）
#     /usr/local/bin/asusfan-gui        图形窗口
#     /etc/asusfan/config.ini           配置（已存在则不覆盖）
#     /etc/systemd/system/asusfan.service + 桌面入口 + 图标
# ============================================================================
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
PREFIX="${PREFIX:-/usr/local}"
LIBDIR="$PREFIX/lib/asusfan"
BINDIR="$PREFIX/bin"
CONFDIR="${CONFDIR:-/etc/asusfan}"
PY="$(command -v python3 || true)"

c_ok()   { printf '\033[32m%s\033[0m\n' "$*"; }
c_info() { printf '\033[36m==> %s\033[0m\n' "$*"; }
c_warn() { printf '\033[33m!! %s\033[0m\n' "$*"; }
c_err()  { printf '\033[31m%s\033[0m\n' "$*" >&2; }

need_root() { [ "$(id -u)" = 0 ] || { c_err "需要 root：sudo bash install.sh $*"; exit 1; }; }

# ---------------------------------------------------------------------------
do_uninstall() {
    need_root
    c_info "卸载 asusfan"
    systemctl disable --now asusfan 2>/dev/null || true
    rm -f "$BINDIR/asusfan" "$BINDIR/asusfan-daemon" "$BINDIR/asusfan-gui" \
          /etc/systemd/system/asusfan.service \
          /etc/modules-load.d/asusfan.conf \
          /usr/share/applications/asusfan.desktop
    rm -rf "$LIBDIR"
    systemctl daemon-reload 2>/dev/null || true
    c_ok "已卸载。配置保留在 $CONFDIR/config.ini（如需彻底删除：rm -rf $CONFDIR）"
}

install_tk() {
    need_root --tz
    if command -v pacman >/dev/null; then
        pacman -S --noconfirm --needed tk
    elif command -v apt >/dev/null; then
        apt-get update -qq && apt-get install -y python3-tk
    elif command -v dnf >/dev/null; then
        dnf install -y python3-tkinter
    else
        c_warn "未知包管理器，请自行安装 Python 的 tkinter（可选，缺省时用网页界面）"
    fi
}

# ---------------------------------------------------------------------------
if [ "${1:-}" = "--uninstall" ]; then do_uninstall; exit 0; fi
if [ "${1:-}" = "--tz" ]; then install_tk; exit 0; fi
need_root "$@"

[ -n "$PY" ] || { c_err "找不到 python3"; exit 1; }
c_info "python3: $PY ($($PY -V 2>&1))"
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' \
    || { c_err "需要 Python 3.9+"; exit 1; }

# 1) 复制包
c_info "安装 Python 包到 $LIBDIR"
mkdir -p "$LIBDIR"
rm -rf "$LIBDIR/asusfan"
cp -r "$HERE/asusfan" "$LIBDIR/asusfan"
rm -rf "$LIBDIR/asusfan/__pycache__"
[ -d "$HERE/assets" ] && cp -r "$HERE/assets" "$LIBDIR/assets"
# 显式修正权限：源文件可能是 0600（例如由某些编辑器/工具创建），
# 直接 cp -r 会把 600 带到系统目录，导致普通用户执行 asusfan 报 PermissionError。
chmod -R a+rX "$LIBDIR"
find "$LIBDIR" -type f -name '*.py' -exec chmod 644 {} +
find "$LIBDIR" -type d -exec chmod 755 {} +

# 2) 包装脚本
c_info "生成命令 $BINDIR/{asusfan,asusfan-daemon,asusfan-gui}"
write_wrapper() {
    local name="$1" entry="$2"
    cat > "$BINDIR/$name" <<EOF
#!/bin/sh
exec $PY -c "import sys; sys.path.insert(0, '$LIBDIR'); from asusfan.$entry import main; sys.exit(main())" "\$@"
EOF
    chmod 755 "$BINDIR/$name"
}
write_wrapper asusfan cli
write_wrapper asusfan-daemon daemon
write_wrapper asusfan-gui gui

# 3) 配置
mkdir -p "$CONFDIR"
if [ -f "$CONFDIR/config.ini" ]; then
    c_warn "$CONFDIR/config.ini 已存在，保留不覆盖"
else
    c_info "生成默认配置 $CONFDIR/config.ini"
    PYTHONPATH="$LIBDIR" "$PY" - <<'PYEOF'
from asusfan import engine as E
cfg = E.Config(path="/etc/asusfan/config.ini")
cfg.curve = E._default_curve()
cfg.save()
print("  默认曲线:", ", ".join(f"{r.low:g}-{'∞' if r.high>=999 else f'{r.high:g}'}={r.speed}%" for r in cfg.curve))
PYEOF
fi

# 4) systemd
if command -v systemctl >/dev/null && [ -d /etc/systemd/system ]; then
    c_info "安装 systemd 服务"
    sed "s|/usr/local/bin/asusfan-daemon|$BINDIR/asusfan-daemon|" \
        "$HERE/systemd/asusfan.service" > /etc/systemd/system/asusfan.service
    sed "s|/usr/local/bin/asusfan-gui|$BINDIR/asusfan-gui|" \
        "$HERE/systemd/asusfan.desktop" > /usr/share/applications/asusfan.desktop
    cp "$HERE/systemd/modules-load.conf" /etc/modules-load.d/asusfan.conf
    mkdir -p /usr/share/icons/hicolor
    for s in 16 32 48 64 128 256; do
        d="/usr/share/icons/hicolor/${s}x${s}/apps"; mkdir -p "$d"
        [ -f "$HERE/assets/asusfan-$s.png" ] && cp "$HERE/assets/asusfan-$s.png" "$d/asusfan.png"
    done
    systemctl daemon-reload
    gtk-update-icon-cache -f -t /usr/share/icons/hicolor 2>/dev/null || true
    update-desktop-database 2>/dev/null || true
else
    c_warn "没有 systemd，跳过服务安装（可直接 sudo asusfan-daemon 运行）"
fi

# 5) 探测
c_info "硬件探测"
"$BINDIR/asusfan" probe 2>&1 | sed 's/^/    /' || true

# 6) 自启
if [ "${1:-}" = "--autostart" ]; then
    c_info "开机自启"
    systemctl enable --now asusfan
    sleep 2
    systemctl --no-pager status asusfan 2>&1 | sed 's/^/    /' | head -12 || true
fi

cat <<EOF

$(c_ok "安装完成")

  常用命令
    asusfan probe               查看硬件后端（决定用哪条路控制风扇）
    sudo asusfan-daemon         手动以 root 运行控制服务
    asusfan-gui                 打开图形控制窗口
    asusfan status              命令行查看状态
    asusfan level 60            手动 60%
    asusfan auto                切回自动温控
    asusfan restore             立即交还 BIOS/EC 自动控制

  开机自启
    sudo systemctl enable --now asusfan

  原生窗口（可选，需要 tkinter；没有则自动用网页界面）
    sudo bash install.sh --tz

  卸载
    sudo bash install.sh --uninstall
EOF
