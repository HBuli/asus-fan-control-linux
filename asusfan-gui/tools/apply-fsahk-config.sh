#!/usr/bin/env bash
# apply-fsahk-config.sh — 把 Windows 侧 FS.ahk 的 config.ini 整套搬到 Linux
#
#   sudo bash apply-fsahk-config.sh
#
# 做四件事：
#   1. 同步最新代码到 /usr/local/lib/asusfan（含 sort_curve 的区间空隙保留修复）
#   2. 重启 asusfan 守护进程让新代码生效
#   3. 读取 Windows 的 config.ini（UTF-16）并整份应用到 Linux 配置
#   4. 打印结果（含曲线、空隙提示、当前状态）
set -uo pipefail

SRC="/home/Hbuli/linux华硕风扇控制/asusfan-gui"
LIB="/usr/local/lib/asusfan"
PY="$(command -v python3)"

ok() { printf '  \033[32m✓\033[0m %s\n' "$*"; }
bad() { printf '  \033[31m✗\033[0m %s\n' "$*"; }
hr() { printf '\n\033[1m===== %s =====\033[0m\n' "$*"; }

[ "$(id -u)" = 0 ] || { echo "需要 root: sudo bash $0"; exit 1; }
[ -d "$SRC/asusfan" ] || { bad "找不到 $SRC/asusfan"; exit 1; }

hr "1. 同步代码"
for f in "$SRC"/asusfan/*.py; do
    install -m 644 "$f" "$LIB/asusfan/$(basename "$f")" || bad "复制失败: $f"
done
chmod -R a+rX "$LIB"
ok "已同步 $(ls "$SRC"/asusfan/*.py | wc -l) 个模块"
grep -q '允许区间空隙' "$LIB/asusfan/engine.py" \
    && ok "engine.py 含区间空隙保留修复" \
    || bad "engine.py 未更新（曲线空隙会被填平）"

install -m 755 "$SRC/tools/import-fsahk-config.py" /usr/local/bin/import-fsahk-config 2>/dev/null \
    && ok "已安装 /usr/local/bin/import-fsahk-config"

hr "2. 重启守护进程"
systemctl restart asusfan 2>/dev/null || bad "systemctl restart asusfan 失败"
for i in $(seq 1 20); do
    sleep 0.5
    asusfan status >/dev/null 2>&1 && break
done
if asusfan status >/dev/null 2>&1; then
    ok "asusfan 已就绪"
else
    bad "asusfan 未响应，请看: journalctl -u asusfan -n 30"
fi

hr "3. 导入 Windows FS.ahk 配置"
if "$PY" "$SRC/tools/import-fsahk-config.py"; then
    ok "配置已应用并保存到 /etc/asusfan/config.ini"
else
    bad "导入失败"
fi

hr "4. 当前状态"
asusfan status 2>&1 | "$PY" -c "
import json,sys
try:
    s=json.load(sys.stdin)
    b=s.get('fan_backend') or {}
    print(f\"    模式={s.get('mode')}  温度={s.get('cpu_temp')}°C  \"
          f\"档位={s.get('last_applied')}  转速={s.get('fan_rpm')} RPM\")
    print(f\"    后端={b.get('backend')}  {b.get('note','')}\")
    print(f\"    原因={s.get('reason')}\")
except Exception as e:
    print('    解析失败:', e)
"

hr "5. 重启图形界面（让对齐修复生效）"
GUIPID=$(ss -ltnp 2>/dev/null | grep '127.0.0.1:8737' | grep -oP 'pid=\K[0-9]+' | head -1)
if [ -n "${GUIPID:-}" ]; then
    kill "$GUIPID" 2>/dev/null && ok "已停止旧 GUI (pid $GUIPID)"
    sleep 1
fi
su - Hbuli -c 'setsid nohup /usr/local/bin/asusfan-gui --no-browser >/tmp/asusfan-gui.log 2>&1 &' 2>/dev/null || true
sleep 4
if ss -ltn 2>/dev/null | grep -q '127.0.0.1:8737'; then
    ok "GUI 已重启 → http://127.0.0.1:8737/  （浏览器请按 Ctrl+F5 强制刷新）"
else
    bad "GUI 未自动启动，请手动运行: asusfan-gui"
fi

hr "完成"
cat <<'EOF'
  已把 Windows 侧 FS.ahk 的 config.ini 整套搬到 Linux：

    · 温度曲线 9 档（Low/High/Speed 逐条对应，含区间空隙语义）
    · 智能安静 QuietFactor / 快散 FastFactor / 快散时长
    · 升温窗口 RiseWindow / 升温阈值 RiseThreshold
    · 符号飘落 SymEnabled / SymCount
    · 高温安全兜底 SafeGuard 高/低/转速
    · 检测间隔 CheckInterval / 温度容差 TempTolerance
    · 默认模式 AutoMode / 手动档位 ManualSpeed

  查看 / 重新导入：
    import-fsahk-config --print          # 看当前设置
    import-fsahk-config                  # 再导入一次
    import-fsahk-config --ini <路径>      # 指定其它 config.ini

  注意：本机没有图形界面的"符号飘落"效果（那是 AHK 的悬浮窗动画），
        SymEnabled/SymCount 会被保存但不产生视觉效果 —— 其余参数全部生效。
EOF
