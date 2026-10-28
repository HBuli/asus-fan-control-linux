#!/usr/bin/env bash
# enable-bridge-backend.sh — 启用 ec-bridge 风扇后端（最后一步）
#
#   sudo bash enable-bridge-backend.sh
#
# 做四件事：
#   1. 同步最新代码（含 asusfan/hw_bridge.py）
#   2. 确保 ec-bridge 服务在跑
#   3. 让 asusfan.service 依赖 ec-bridge
#   4. 重启 asusfan 并做真机验证（读温度/RPM、设 PWM、读回 RPM）
set -uo pipefail

SRC="/home/Hbuli/linux华硕风扇控制/asusfan-gui"
LIB="/usr/local/lib/asusfan"
LOG="/tmp/enable-bridge-$(date +%H%M%S).log"
chmod 644 "$LOG" 2>/dev/null
exec > >(tee -a "$LOG") 2>&1

hr() { printf '\n\033[1m===== %s =====\033[0m\n' "$*"; }
ok() { printf '  \033[32m✓\033[0m %s\n' "$*"; }
bad() { printf '  \033[31m✗\033[0m %s\n' "$*"; }

[ "$(id -u)" = 0 ] || { echo "需要 root: sudo bash $0"; exit 1; }

hr "1. 同步代码到 $LIB"
[ -d "$SRC/asusfan" ] || { bad "找不到 $SRC/asusfan"; exit 1; }
rm -rf "$LIB/asusfan"
cp -r "$SRC/asusfan" "$LIB/asusfan"
rm -rf "$LIB/asusfan/__pycache__"
chmod -R a+rX "$LIB"
find "$LIB/asusfan" -name '*.py' -exec chmod 644 {} +
ok "已同步（含 hw_bridge.py）"
ls "$LIB/asusfan/" | tr '\n' ' '; echo

hr "2. 确保 ec-bridge 在跑"
if ! systemctl is-active --quiet ec-bridge; then
    systemctl start ec-bridge || bad "启动失败"
fi
sleep 1
if [ -S /run/ecbridge.sock ]; then
    ok "ec-bridge 就绪（socket 权限 $(stat -c %a /run/ecbridge.sock)）"
    python3 "$LIB/asusfan/hw_bridge.py" 2>&1 | head -12 | sed 's/^/    /'
else
    bad "ecbridge.sock 不存在"
fi

hr "3. 让 asusfan.service 依赖 ec-bridge"
UNIT=/etc/systemd/system/asusfan.service
if [ -f "$UNIT" ]; then
    cp "$UNIT" "$UNIT.bak.$(date +%s)"
    # 加入依赖 + 确保 ec_sys（ec-bridge 已负责，但保留无害）
    if ! grep -q 'ec-bridge.service' "$UNIT"; then
        sed -i 's|^After=.*|After=local-fs.target sysinit.target ec-bridge.service\nWants=ec-bridge.service|' "$UNIT"
        ok "已加入 After/Wants=ec-bridge.service"
    else
        ok "依赖已存在"
    fi
    systemctl daemon-reload
else
    bad "找不到 $UNIT"
fi

hr "4. 重启 asusfan 并验证"
pkill -f asusfan-daemon 2>/dev/null
systemctl restart asusfan 2>/dev/null || true
for i in $(seq 1 20); do sleep 0.5; asusfan status >/dev/null 2>&1 && break; done

echo "  --- status ---"
asusfan status 2>&1 | python3 -c "
import json,sys
try:
    s=json.load(sys.stdin)
    b=s.get('fan_backend',{})
    print(f\"    后端: {b.get('backend')}  可写: {b.get('writable')}\")
    print(f\"    {b.get('note','')}\")
    print(f\"    温度={s.get('cpu_temp')}°C  风扇={s.get('fan_percent')}%  档位={s.get('last_applied')}  模式={s.get('mode')}\")
except Exception as e:
    print('    解析失败:', e)
" 2>&1 | head -8

echo "  --- 真机写入验证（通过应用）---"
echo "  （注意听风扇；每档 4 秒）"
for pct in 0 60 100 0; do
    asusfan level $pct >/dev/null 2>&1
    sleep 4
    rpm=$(python3 "$LIB/asusfan/hw_bridge.py" 2>/dev/null | grep -oP 'RPM=\K[0-9]+' | head -1)
    printf "    设 %3s%%  →  RPM=%s\n" "$pct" "${rpm:-?}"
done

echo "  --- 交还自动控制 ---"
asusfan auto >/dev/null 2>&1 || asusfan restore >/dev/null 2>&1
sleep 2
systemctl restart asusfan 2>/dev/null || true
sleep 2
asusfan status 2>&1 | python3 -c "
import json,sys
try:
    s=json.load(sys.stdin)
    print(f\"    模式={s.get('mode')}  温度={s.get('cpu_temp')}°C  档位={s.get('last_applied')}\")
except Exception: pass
"

hr "完成"
cat <<'EOF'
  现在可用的操作（全部不需要 sudo）:

    asusfan status                 查看状态（含后端/RPM）
    asusfan level 60               手动 60%
    asusfan auto                   切回自动温控
    asusfan restore                立即交还 EC 自动控制
    asusfan-gui                    打开图形控制窗口

  服务:
    systemctl status asusfan ec-bridge
    systemctl restart asusfan

  后端说明:
    ec-bridge 通过 ASUS 私有端口 0x25C/0x25D 直接下命令，
    实测与 Windows 的 AsusFanControl.exe 控制能力一致：
      PWM=0   → 0 RPM
      PWM=120 → ~2200 RPM
      PWM=255 → ~3500 RPM
EOF
echo "  日志: $LOG"
