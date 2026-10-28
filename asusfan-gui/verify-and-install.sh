#!/usr/bin/env bash
# verify-and-install.sh — 安装 asusfan 并做真机端到端验证
#
# 前置：先在有终端的窗口里执行 `sudo -v`（输一次密码），再运行本脚本。
# 用法： sudo -v ; sudo bash verify-and-install.sh [--skip-install]
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
LOG="/tmp/asusfan-verify-$(date +%H%M%S).log"
: > "$LOG"; chmod 644 "$LOG"
exec > >(tee -a "$LOG") 2>&1

hr() { printf '\n===== %s =====\n' "$*"; }
ok() { printf '  \033[32m✓\033[0m %s\n' "$*"; }
bad() { printf '  \033[31m✗\033[0m %s\n' "$*"; }
warn() { printf '  \033[33m!\033[0m %s\n' "$*"; }

[ "$(id -u)" = 0 ] || { echo "请用 sudo 运行： sudo bash $0"; exit 1; }
ok "以 root 运行 (uid=0)"

SKIP_INSTALL=0
[ "${1:-}" = "--skip-install" ] && SKIP_INSTALL=1

# ---------------------------------------------------------------------------
hr "1. 打开 EC 读写接口"
if modprobe ec_sys write_support=1 2>/dev/null; then
  ok "ec_sys 已加载 (write_support=$(cat /sys/module/ec_sys/parameters/write_support))"
else
  warn "modprobe 失败（可能已内置或已加载）"
fi
ECIO=/sys/kernel/debug/ec/ec0/io
if [ -e "$ECIO" ]; then
  ok "EC 接口存在: $ECIO"
  python3 - "$ECIO" <<'PY'
import sys
p = sys.argv[1]
d = open(p, 'rb').read()
print(f"     QFAN(0x61)=0x{d[0x61]:02x}  EC62=0x{d[0x62]:02x}  EC66=0x{d[0x66]:02x}  OSDT(0xBD)=0x{d[0xBD]:02x}")
print(f"     EC 温度寄存器 0x70-0x75: {' '.join(str(d[o]) for o in range(0x70, 0x76))}")
sys.exit(0 if d[0xBD] == 1 else 3)
PY
  [ $? -eq 0 ] && ok "OSDT=1，ECD2 可生效" || bad "OSDT != 1，EC 写入可能无效"
else
  bad "找不到 $ECIO"
fi

# ---------------------------------------------------------------------------
if [ "$SKIP_INSTALL" = 0 ]; then
  hr "2. 安装到系统"
  bash "$HERE/install.sh" && ok "install.sh 完成" || bad "install.sh 失败"
else
  hr "2. 跳过安装（--skip-install）"
fi

# ---------------------------------------------------------------------------
hr "3. 硬件探测（由安装后的命令执行）"
asusfan probe || warn "asusfan probe 退出码非 0"
echo "  --- 非 root 视角（应显示需要 root）---"
if command -v su >/dev/null && id -u 1000 >/dev/null 2>&1; then
  su -s /bin/sh "$(id -un 1000)" -c 'asusfan probe' 2>&1 | head -8 | sed 's/^/    /'
fi

# ---------------------------------------------------------------------------
hr "4. 启动守护进程（先用默认配置）"
mkdir -p /etc/asusfan
[ -f /etc/asusfan/config.ini ] || asusfan probe >/dev/null 2>&1
systemctl stop asusfan 2>/dev/null
pkill -f asusfan-daemon 2>/dev/null
sleep 0.5
nohup asusfan-daemon -c /etc/asusfan/config.ini > /tmp/asusfan-daemon.log 2>&1 &
for i in $(seq 1 30); do
  sleep 0.3
  asusfan status >/dev/null 2>&1 && break
done
asusfan status 2>&1 | head -40 | sed 's/^/    /'
asusfan status >/dev/null 2>&1 && ok "守护进程已就绪" || bad "守护进程未就绪"

# ---------------------------------------------------------------------------
hr "5. 实时状态采样（5 秒）"
for i in 1 2 3 4 5; do
  python3 - <<'PY'
import json, subprocess
s = json.loads(subprocess.run(["asusfan","status"],capture_output=True,text=True).stdout or "{}")
print(f"    t={s.get('uptime')}s 温度={s.get('cpu_temp')}°C 风扇={s.get('fan_percent')}% "
      f"档位={s.get('last_applied')}% 模式={s.get('mode')} | {s.get('reason')}")
PY
  sleep 1
done

# ---------------------------------------------------------------------------
hr "6. 真机写入验证：手动 60% → 读回 → 交还自动"
echo "  （注意听风扇声音变化；下面每次写入都会回读校验）"
before=$(python3 -c "import json,subprocess;print(json.loads(subprocess.run(['asusfan','status'],capture_output=True,text=True).stdout).get('fan_percent'))")
echo "    写入前风扇 = ${before}%"
asusfan level 60 >/dev/null 2>&1
sleep 2
mid=$(python3 -c "import json,subprocess;s=json.loads(subprocess.run(['asusfan','status'],capture_output=True,text=True).stdout);print(s.get('fan_percent'),s.get('last_applied'))")
echo "    手动 60% 后 = $mid"
asusfan restore >/dev/null 2>&1
sleep 2
after=$(python3 -c "import json,subprocess;s=json.loads(subprocess.run(['asusfan','status'],capture_output=True,text=True).stdout);print(s.get('fan_percent'))")
echo "    交还自动后 = ${after}%"

# ---------------------------------------------------------------------------
hr "7. EC 原始寄存器交叉验证（最近 3 次写入是否真的落到 0x61）"
python3 - "$ECIO" <<'PY'
import sys
d = open(sys.argv[1], 'rb').read()
print(f"    EC RAM[0x61] = 0x{d[0x61]:02x}  ({d[0x61]})  → 换算 {round(d[0x61]*100/15)}%")
PY

# ---------------------------------------------------------------------------
hr "8. 守护进程日志（最后 25 行）"
tail -25 /tmp/asusfan-daemon.log | sed 's/^/    /'

hr "9. 收尾"
echo "  验证脚本日志: $LOG"
echo "  守护进程日志: /tmp/asusfan-daemon.log"
cat <<'EOF'

  下一步（确认写入正常后）：
    sudo systemctl enable --now asusfan     # 改成开机自启
    asusfan-gui                             # 打开图形控制窗口
    sudo bash install.sh --tz               # 可选：装 tkinter 启用原生窗口
    asusfan restore                         # 任何时候交还 BIOS/EC 自动控制
EOF
