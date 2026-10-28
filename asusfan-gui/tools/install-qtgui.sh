#!/usr/bin/env bash
# install-qtgui.sh — 安装 PyQt6 桌面控制界面（FS 命令 + 快捷方式 + 开机自启）
#
#   sudo bash install-qtgui.sh              安装
#   sudo bash install-qtgui.sh --uninstall  卸载（恢复 asusfan 守护进程）
#
# 安装后：
#   * 终端输入 `FS` 打开控制界面
#   * 应用菜单出现「风扇控制」
#   * 开机自动启动（静默驻留系统托盘）
#
# 说明：本界面自带控制循环，与 asusfan 守护进程功能重叠，
#       为避免两个进程抢着写 PWM，安装时会停用 asusfan.service
#       （保留 ec-bridge.service —— 它只提供免 root 的端口访问能力）。
set -uo pipefail

SRC="/home/Hbuli/linux华硕风扇控制/asusfan-gui"
LIB="/usr/local/lib/asusfan"
BIN="/usr/local/bin"
APP_DESKTOP="/usr/share/applications/asusfan-qt.desktop"
PY="$(command -v python3)"
USER_NAME="${SUDO_USER:-Hbuli}"
USER_HOME="$(getent passwd "$USER_NAME" 2>/dev/null | cut -d: -f6)"
[ -n "$USER_HOME" ] || USER_HOME="/home/$USER_NAME"
AUTOSTART_DIR="$USER_HOME/.config/autostart"

ok()  { printf '  \033[32m✓\033[0m %s\n' "$*"; }
bad() { printf '  \033[31m✗\033[0m %s\n' "$*"; }
inf() { printf '  \033[36m·\033[0m %s\n' "$*"; }
hr()  { printf '\n\033[1m===== %s =====\033[0m\n' "$*"; }

[ "$(id -u)" = 0 ] || { echo "需要 root: sudo bash $0"; exit 1; }

# ---------------------------------------------------------------------------
if [ "${1:-}" = "--uninstall" ]; then
    hr "卸载 PyQt6 桌面界面"
    rm -f "$BIN/FS" "$APP_DESKTOP" "$AUTOSTART_DIR/asusfan-tray.desktop"
    su - "$USER_NAME" -c 'pkill -f "asusfan.qtgui" 2>/dev/null' || true
    systemctl enable --now asusfan 2>/dev/null && ok "已恢复 asusfan 守护进程"
    update-desktop-database /usr/share/applications 2>/dev/null || true
    ok "已卸载（代码与配置保留）"
    exit 0
fi

hr "1. 检查依赖"
if "$PY" -c "import PyQt6.QtWidgets" 2>/dev/null; then
    ok "PyQt6 已安装（$("$PY" -c 'from PyQt6.QtCore import PYQT_VERSION_STR as v; print(v)' 2>/dev/null)）"
else
    bad "缺少 PyQt6"
    echo
    echo "    请先安装，然后重新运行本脚本："
    echo "        sudo pacman -S python-pyqt6"
    echo
    exit 1
fi
if systemctl is-active --quiet ec-bridge; then
    ok "ec-bridge 服务在运行（提供免 root 的寄存器访问）"
else
    inf "ec-bridge 未运行，尝试启动…"
    systemctl start ec-bridge 2>/dev/null && ok "已启动 ec-bridge" || bad "ec-bridge 启动失败"
fi

hr "2. 同步代码"
[ -d "$SRC/asusfan" ] || { bad "找不到 $SRC/asusfan"; exit 1; }
for f in "$SRC"/asusfan/*.py; do
    install -m 644 "$f" "$LIB/asusfan/$(basename "$f")" || bad "复制失败: $f"
done
# 图标（桌面快捷方式要用）
if [ -d "$SRC/assets" ]; then
    for sz in 16 32 48 64 128 256 512; do
        src="$SRC/assets/asusfan-$sz.png"
        [ -f "$src" ] || continue
        dst="/usr/share/icons/hicolor/${sz}x${sz}/apps"
        mkdir -p "$dst"
        install -m 644 "$src" "$dst/asusfan.png"
    done
    ok "图标已安装"
fi
rm -rf "$LIB/asusfan/__pycache__"
chmod -R a+rX "$LIB"
ok "已同步 $(ls "$SRC"/asusfan/*.py | wc -l) 个模块（含 ec_direct.py / qtgui.py）"

# 让桌面界面（普通用户身份）能直接保存设置，避免每次回退到用户目录
if [ -f /etc/asusfan/config.ini ]; then
    chmod 666 /etc/asusfan/config.ini \
        && ok "已放开 /etc/asusfan/config.ini 写权限（供界面保存设置）"
fi

hr "2.5 导入 Windows 侧 FS.ahk 配置（若检测到）"
WININI="$(ls /mnt/win*/AsusFanControl/config.ini 2>/dev/null | head -1)"
if [ -n "$WININI" ]; then
    inf "找到: $WININI"
    "$PY" "$SRC/tools/import-fsahk-config.py" --write /etc/asusfan/config.ini \
        && ok "FS.ahk 配置已写入 /etc/asusfan/config.ini（9 档曲线等）" \
        || bad "导入失败（保留原有配置）"
else
    inf "未找到 Windows 的 config.ini，跳过（可在界面里手动设置曲线）"
fi

hr "3. 安装 FS 命令"
install -m 755 "$SRC/tools/FS" "$BIN/FS"
ok "$BIN/FS"
"$BIN/FS" --help >/dev/null 2>&1 && ok "FS 可执行（--help 正常）" || inf "FS 首次运行会加载 PyQt6"

hr "4. 安装桌面快捷方式"
install -m 644 "$SRC/tools/asusfan-qt.desktop" "$APP_DESKTOP"
update-desktop-database /usr/share/applications 2>/dev/null || true
gtk-update-icon-cache -f -t /usr/share/icons/hicolor 2>/dev/null || true
ok "应用菜单项：风扇控制 → $APP_DESKTOP"

hr "5. 配置开机自启（托盘常驻）"
mkdir -p "$AUTOSTART_DIR"
install -m 644 -o "$USER_NAME" -g "$(id -gn "$USER_NAME")" \
    "$SRC/tools/asusfan-tray-autostart.desktop" \
    "$AUTOSTART_DIR/asusfan-tray.desktop"
ok "$AUTOSTART_DIR/asusfan-tray.desktop（登录后静默启动，驻留托盘）"

hr "6. 避免与守护进程抢控制权"
if systemctl is-active --quiet asusfan; then
    systemctl disable --now asusfan 2>/dev/null \
        && ok "已停用 asusfan.service（界面自带控制循环，避免冲突）" \
        || inf "停用 asusfan.service 失败，请手动确认"
else
    ok "asusfan.service 未运行（无需处理）"
fi
inf "ec-bridge.service 保持启用（只提供端口访问，不参与控温）"

hr "7. 验证"
echo "  --- 寄存器通道 ---"
su - "$USER_NAME" -c "$PY $LIB/asusfan/ec_direct.py" 2>&1 | head -12 | sed 's/^/    /'

hr "完成"
cat <<EOF
  现在可以：

    终端输入   FS               打开控制界面
    应用菜单   风扇控制
    托盘图标   左键点击唤回窗口 / 右键菜单

  开机自启：$AUTOSTART_DIR/asusfan-tray.desktop
            （登录后静默启动并驻留托盘，关闭窗口不退出）

  服务状态：
    systemctl status ec-bridge      ← 端口访问服务（保持运行）
    systemctl status asusfan        ← 已停用（界面接管控温）

  卸载：
    sudo bash $0 --uninstall
EOF
