#!/usr/bin/env bash
# test-fan-control2.sh — 对比 10% 与 100% 两个极端档位
#
#   sudo bash test-fan-control2.sh
#
# 做法
#   1. 停掉 asusfan 守护进程（否则它会覆盖档位）
#   2. 听觉对比：10% 保持 10 秒 → 100% 保持 10 秒（跨度大，容易分辨）
#   3. 热力学对比（客观）：CPU 满载 25 秒，分别在 10% 和 100% 下测升温速率
#      —— 如果风扇真的在转得更快，同样负载下 100% 的温度应该明显更低/更平
#   4. 顺便把 EC RAM 全程快照留下来，找随档位变化的字节
#
# 结束时会写 0 档并把服务恢复。
set -uo pipefail

LOG="/tmp/fan-test2-$(date +%H%M%S).log"
: > "$LOG"; chmod 644 "$LOG"; exec > >(tee -a "$LOG") 2>&1

hr() { printf '\n\033[1m===== %s =====\033[0m\n' "$*"; }
ok() { printf '  \033[32m✓\033[0m %s\n' "$*"; }
inf() { printf '  \033[36m·\033[0m %s\n' "$*"; }

[ "$(id -u)" = 0 ] || { echo "请用 sudo 运行"; exit 1; }
D=/sys/kernel/debug/asus-nb-wmi
EC=/sys/kernel/debug/ec/ec0/io
DEVID=0x00110019

mountpoint -q /sys/kernel/debug || mount -t debugfs none /sys/kernel/debug
modprobe ec_sys write_support=1 2>/dev/null

# ---- 停守护进程 ------------------------------------------------------------
hr "0. 暂停控制服务（避免它覆盖档位）"
SVC_WAS_ACTIVE=0
if systemctl is-active --quiet asusfan 2>/dev/null; then
  SVC_WAS_ACTIVE=1; systemctl stop asusfan && ok "asusfan 服务已停止"
fi
if pkill -f asusfan-daemon 2>/dev/null; then sleep 1; ok "残留守护进程已清理"; fi

# ---- 底层函数 --------------------------------------------------------------
set_fan() {   # $1 = 0..100
  python3 - "$1" <<'PY'
import sys
D='/sys/kernel/debug/asus-nb-wmi'
open(D+'/method_id','w').write('0x53564544')     # DEVS
open(D+'/dev_id','w').write('0x00110019')
open(D+'/ctrl_param','w').write(str(int(sys.argv[1])))
print(open(D+'/call').read().strip())
PY
}
temp_now() {
  for h in /sys/class/hwmon/hwmon*; do
    [ "$(cat $h/name 2>/dev/null)" = k10temp ] && { awk '{printf "%.2f", $1/1000}' "$h/temp1_input"; return; }
  done
  echo "0"
}
ec_dump() { [ -e "$EC" ] && python3 -c "
d=open('$EC','rb').read(); print(' '.join(f'{b:02x}' for b in d))"; }

# ---- 1. 确认通道 -----------------------------------------------------------
hr "1. 通道确认"
inf "DEVS(0x00110019, 10) = $(set_fan 10)"
sleep 1
inf "DEVS(0x00110019, 100) = $(set_fan 100)"

# ---- 2. 听觉对比（大跨度，每档 10 秒）--------------------------------------
hr "2. 听觉对比：10% 保持 10 秒 → 100% 保持 10 秒"
echo "  ┌────────────────────────────────────────────────┐"
echo "  │  先听 10%（低档），再听 100%（最高档），比较响度  │"
echo "  └────────────────────────────────────────────────┘"
set_fan 10 >/dev/null
for i in 10 9 8 7 6 5 4 3 2 1; do printf "\r  >>> 当前 10%%   倒计时 %2d 秒 " "$i"; sleep 1; done
echo
set_fan 100 >/dev/null
for i in 10 9 8 7 6 5 4 3 2 1; do printf "\r  >>> 当前 100%%  倒计时 %2d 秒 " "$i"; sleep 1; done
echo
set_fan 10 >/dev/null
for i in 6 5 4 3 2 1; do printf "\r  >>> 回到 10%%   倒计时 %2d 秒 " "$i"; sleep 1; done
echo

# ---- 3. 热力学对比 ---------------------------------------------------------
hr "3. 热力学对比（客观判定，约 60 秒）"
NCPU=$(nproc)
inf "CPU 核数 $NCPU；每轮满载 25 秒"

load_start() {
  LOAD_PIDS=()
  for _ in $(seq 1 "$NCPU"); do yes > /dev/null & LOAD_PIDS+=($!); done
}
load_stop() { for p in "${LOAD_PIDS[@]:-}"; do kill "$p" 2>/dev/null; done; wait 2>/dev/null; }

measure() {   # $1 = 档位, $2 = 起始温度
  local p=$1 t0=$2
  set_fan "$p" >/dev/null
  sleep 1
  local t_start t_end peak samples rise
  t_start=$(temp_now)
  load_start
  peak=$t_start
  for i in $(seq 1 25); do
    sleep 1
    local t; t=$(temp_now)
    awk -v a="$t" -v b="$peak" 'BEGIN{exit !(a>b)}' && peak=$t
  done
  t_end=$(temp_now)
  load_stop
  sleep 3
  echo "$t_start $t_end $peak"
}

inf "等待 CPU 冷却到 55°C 以下…"
for i in $(seq 1 60); do
  t=$(temp_now)
  awk -v a="$t" 'BEGIN{exit !(a<55)}' && break
  printf "\r    当前 %.1f°C（等待降温）   " "$t"
  sleep 2
done
echo

inf "第 1 轮：风扇 10%（满载 25 秒）"
read1=$(measure 10 "$(temp_now)")
sleep 4
inf "第 2 轮：风扇 100%（满载 25 秒）"
read2=$(measure 100 "$(temp_now)")

python3 - "$read1" "$read2" <<'PY'
import sys
a=[float(x) for x in sys.argv[1].split()]
b=[float(x) for x in sys.argv[2].split()]
print()
print(f"    风扇 10% : 起始 {a[0]:5.1f}°C → 结束 {a[1]:5.1f}°C  峰值 {a[2]:5.1f}°C   升温 {a[1]-a[0]:+.1f}°C")
print(f"    风扇 100%: 起始 {b[0]:5.1f}°C → 结束 {b[1]:5.1f}°C  峰值 {b[2]:5.1f}°C   升温 {b[1]-b[0]:+.1f}°C")
d = (a[1]-a[0]) - (b[1]-b[0])
print()
print(f"    升温差值 = {d:+.1f}°C")
if d > 2.0:
    print("    \033[32m→ 风扇 100% 明显更凉：控制通道真实有效 ✓\033[0m")
elif d > 0.7:
    print("    \033[33m→ 有差异但不强：通道可能有效但风扇调节幅度有限\033[0m")
else:
    print("    \033[31m→ 无明显差异：写这个通道没有真正改变风扇转速\033[0m")
PY

# ---- 4. EC 快照对比 --------------------------------------------------------
hr "4. EC RAM 在 10% 与 100% 下的差异"
if [ -e "$EC" ]; then
  set_fan 10 >/dev/null; sleep 3; A=$(ec_dump)
  set_fan 100 >/dev/null; sleep 3; B=$(ec_dump)
  python3 - "$A" "$B" <<'PY'
import sys
a=[int(x,16) for x in sys.argv[1].split()]
b=[int(x,16) for x in sys.argv[2].split()]
print("    随 10%→100% 变化的偏移：")
n=0
for i,(x,y) in enumerate(zip(a,b)):
    if x!=y:
        n+=1
        print(f"      0x{i:02x}: {x:3d} (0x{x:02x}) → {y:3d} (0x{y:02x})")
if n==0: print("      （无变化）")
PY
else
  inf "EC 不可用"
fi

# ---- 5. 恢复 ---------------------------------------------------------------
hr "5. 恢复"
set_fan 0 >/dev/null && ok "已写 0 档（交还 EC 自动）"
[ "$SVC_WAS_ACTIVE" = 1 ] && { systemctl start asusfan && ok "asusfan 服务已恢复"; }
echo "  日志: $LOG"
cat <<'EOF'

  请把第 2 步的听觉感受 + 第 3 步的表格贴回来。
  判读：
    * 第 3 步升温差值 > 2°C  → 通道真实有效，我把它固化进应用默认配置
    * 差值很小/为负           → 该通道只是"登记档位"，EC 仍自主控速，需要换方案
    * 第 4 步若出现 0x61 之外的规律性字节 → 那可能就是真实转速寄存器
EOF
