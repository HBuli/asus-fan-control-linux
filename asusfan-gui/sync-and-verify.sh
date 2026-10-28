#!/usr/bin/env bash
# sync-and-verify.sh — 把最新源码同步到系统、启用服务、做完整体检
#
#   sudo bash sync-and-verify.sh
#
# 只需运行一次。之后日常使用都用 systemd 管理，不需要再 sudo。
set -uo pipefail

SRC="/home/Hbuli/linux华硕风扇控制/asusfan-gui"
LOG="/tmp/asusfan-sync-$(date +%H%M%S).log"
chmod 644 "$LOG" 2>/dev/null
exec > >(tee -a "$LOG") 2>&1

hr() { printf '\n===== %s =====\n' "$*"; }
ok() { printf '  \033[32m✓\033[0m %s\n' "$*"; }
bad() { printf '  \033[31m✗\033[0m %s\n' "$*"; }
warn() { printf '  \033[33m!\033[0m %s\n' "$*"; }

[ "$(id -u)" = 0 ] || { echo "请用 sudo 运行: sudo bash $0"; exit 1; }

hr "1. 同步最新源码到 /usr/local"
rm -rf /usr/local/lib/asusfan/asusfan
cp -r "$SRC/asusfan" /usr/local/lib/asusfan/asusfan
rm -rf /usr/local/lib/asusfan/asusfan/__pycache__
cp -r "$SRC/assets" /usr/local/lib/asusfan/assets
chmod -R a+rX /usr/local/lib/asusfan
find /usr/local/lib/asusfan -type f -name '*.py' -exec chmod 644 {} +
find /usr/local/lib/asusfan -type d -exec chmod 755 {} +
ok "已同步（权限 a+rX，普通用户可读）"
python3 -m py_compile /usr/local/lib/asusfan/asusfan/*.py && ok "编译检查通过"

hr "2. 确保 ec_sys 已加载"
modprobe ec_sys write_support=1 2>/dev/null
[ -e /sys/kernel/debug/ec/ec0/io ] && ok "EC 接口就绪" || warn "EC 接口缺失"

hr "3. 重启控制服务（换成 systemd 托管，不再用 nohup）"
pkill -f asusfan-daemon 2>/dev/null
sleep 1
if [ -f /etc/systemd/system/asusfan.service ]; then
  systemctl daemon-reload
  systemctl enable --now asusfan && ok "asusfan.service 已启用并启动"
  sleep 3
  systemctl --no-pager --full status asusfan 2>&1 | head -14 | sed 's/^/    /'
else
  bad "找不到 /etc/systemd/system/asusfan.service"
fi

hr "4. 服务就绪检查"
for i in $(seq 1 20); do
  sleep 0.5
  asusfan status >/dev/null 2>&1 && break
done
asusfan status >/dev/null 2>&1 && ok "守护进程响应正常" || bad "守护进程无响应"

hr "5. 硬件探测（普通用户视角）"
su -s /bin/sh "$(id -un 1000)" -c 'asusfan probe' 2>&1 | sed 's/^/    /'

hr "6. 真机写入验证：手动 40% → 回读 → 交还自动"
echo "  （注意听风扇声音，40% 是偏低档，约 4 秒后自动交还）"
before=$(asusfan status | python3 -c "import json,sys;print(json.load(sys.stdin).get('fan_percent'))" 2>/dev/null)
echo "    写入前风扇 = ${before}%"
asusfan level 40 >/dev/null 2>&1 && ok "已下发 手动 40%" || bad "下发失败"
sleep 3
mid=$(asusfan status | python3 -c "import json,sys;s=json.load(sys.stdin);print(f\"风扇={s.get('fan_percent')}% 档位={s.get('last_applied')}\")" 2>/dev/null)
echo "    写入后 = $mid"
echo "    EC RAM[0x61] = $(python3 -c "
d=open('/sys/kernel/debug/ec/ec0/io','rb').read()
print(f'0x{d[0x61]:02x} ({d[0x61]}) → {round(d[0x61]*100/15)}%')" 2>/dev/null)"
asusfan restore >/dev/null 2>&1 && ok "已交还 BIOS/EC 自动控制"
sleep 2
after=$(asusfan status | python3 -c "import json,sys;print(json.load(sys.stdin).get('fan_percent'))" 2>/dev/null)
echo "    交还后风扇 = ${after}%"

hr "7. 服务日志"
journalctl -u asusfan -n 20 --no-pager 2>&1 | sed 's/^/    /'

hr "8. 完成"
cat <<'EOF'
  现在可以：
    asusfan-gui                    打开图形控制窗口（普通用户即可）
    asusfan status                 命令行看状态
    systemctl status asusfan       看服务
    systemctl restart asusfan      重启服务
    asusfan restore                立即交还 BIOS/EC 自动控制

  开机自启已启用。卸载： sudo bash ~/linux华硕风扇控制/asusfan-gui/install.sh --uninstall
EOF
echo "  本次日志: $LOG"
