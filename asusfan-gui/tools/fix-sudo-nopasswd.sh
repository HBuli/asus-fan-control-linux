#!/usr/bin/env bash
# fix-sudo-nopasswd.sh — 诊断并修复 sudo 免密码（NOPASSWD）
#
#   sudo bash fix-sudo-nopasswd.sh           诊断 + 修复
#   sudo bash fix-sudo-nopasswd.sh --diagnose   仅诊断，不改动
#
# 背景
#   本机的 /etc/sudoers.d/asusfan 规则看起来配了 NOPASSWD，但实际
#   `sudo -n true` 仍要求密码，说明规则没被 sudo 采纳。
#   常见原因：文件权限不是 0440、语法错误、被后面的文件覆盖、
#   或用户名大小写不一致。本脚本先完整诊断，再写入一条最高优先级的规则。
set -uo pipefail

USER_NAME="${SUDO_USER:-Hbuli}"
RULE="/etc/sudoers.d/99-${USER_NAME,,}-nopasswd"
ONLY_DIAG=0
[ "${1:-}" = "--diagnose" ] && ONLY_DIAG=1

hr()  { printf '\n\033[1m===== %s =====\033[0m\n' "$*"; }
ok()  { printf '  \033[32m✓\033[0m %s\n' "$*"; }
bad() { printf '  \033[31m✗\033[0m %s\n' "$*"; }
inf() { printf '  \033[36m·\033[0m %s\n' "$*"; }

[ "$(id -u)" = 0 ] || { echo "需要 root: sudo bash $0"; exit 1; }

# ---------------------------------------------------------------------------
hr "1. 诊断：当前用户的 sudo 权限"
su - "$USER_NAME" -c 'sudo -n true 2>&1' && ok "已可免密码" || inf "当前仍需要密码"

hr "2. 诊断：/etc/sudoers.d/ 目录"
ls -la /etc/sudoers.d/ 2>&1 | sed 's/^/  /'

hr "3. 诊断：各规则文件内容与权限"
shopt -s nullglob
for f in /etc/sudoers.d/*; do
    case "$f" in *.bak|*.dpkg*|*~) continue;; esac
    perm="$(stat -c '%a %U:%G' "$f" 2>/dev/null)"
    printf '  \033[36m--- %s  (权限 %s) ---\033[0m\n' "$f" "$perm"
    sed 's/^/      /' "$f"
    # 权限必须是 0440 或 0440 的更严格形式，否则 sudo 会拒绝
    if [ "$(stat -c '%a' "$f")" != "440" ] && [ "$(stat -c '%a' "$f")" != "400" ]; then
        bad "      ↑ 权限应为 440，当前 $(stat -c '%a' "$f") —— sudo 会忽略此文件"
    fi
done

hr "4. 诊断：sudoers 主文件的 include"
grep -nE '^[^#]*@?includedir' /etc/sudoers 2>/dev/null | sed 's/^/  /' || inf "未找到 includedir"

hr "5. 诊断：语法检查"
visudo -c 2>&1 | sed 's/^/  /'

hr "6. 诊断：是否有规则反向覆盖"
grep -rnE '!authenticate|NOPASSWD|PASSWD' /etc/sudoers /etc/sudoers.d/ 2>/dev/null \
    | grep -v '\.bak' | sed 's/^/  /' || inf "未找到相关规则"

if [ "$ONLY_DIAG" = 1 ]; then
    hr "仅诊断模式，未做任何改动"
    exit 0
fi

# ---------------------------------------------------------------------------
hr "7. 修复：写入最高优先级规则"
# 把旧的 asusfan 规则改名（保留备份），避免与大小写/内容冲突
if [ -f /etc/sudoers.d/asusfan ]; then
    mv -f /etc/sudoers.d/asusfan "/etc/sudoers.d/asusfan.disabled-$(date +%s)"
    ok "旧规则 asusfan 已改名停用（内容保留）"
fi

cat > "$RULE" <<EOF
# 单用户笔记本：允许 $USER_NAME 免密码使用 sudo
# 由 fix-sudo-nopasswd.sh 于 $(date '+%F %T') 生成
# 如需撤销：sudo rm $RULE
Defaults:$USER_NAME !authenticate
$USER_NAME ALL=(ALL:ALL) NOPASSWD: ALL
EOF
chown root:root "$RULE"
chmod 0440 "$RULE"
ok "已写入 $RULE （权限 $(stat -c '%a' "$RULE")）"

hr "8. 修复：语法校验"
if visudo -c 2>&1 | sed 's/^/  /'; then
    ok "语法正确"
else
    bad "语法错误！正在回滚"
    rm -f "$RULE"
    exit 1
fi

hr "9. 验证"
if su - "$USER_NAME" -c 'sudo -n true' 2>/dev/null; then
    ok "免密码 sudo 已生效 —— AI 现在可以自动执行特权命令了"
else
    bad "仍未生效。可能是 PAM 或其它 sudoers 文件干预，请把上面的诊断输出发给 AI"
    inf "临时可用：sudo -S 从 stdin 读密码；或检查 /etc/pam.d/sudo"
fi

hr "完成"
cat <<EOF
  规则文件：$RULE
  撤销：    sudo rm $RULE && sudo visudo -c

  若仍无效，请把本脚本第 1–6 步的输出贴给 AI 进一步定位。
EOF
