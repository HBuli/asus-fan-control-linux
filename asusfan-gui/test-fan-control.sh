#!/usr/bin/env bash
# test-fan-control.sh — 决定性验证：DEVS(0x00110019, N) 是否真的改变风扇转速
#
#   sudo bash test-fan-control.sh
#
# 原理
#   反编译 DSDT 发现 ASUS WMI 的 WMNB 里有分支：
#       If ((IIA0 == 0x00110019)) { Return (FANL (IIA1)) }   // FANL 写 QFAN + ECD2(0x72,0xB4)
#   穷举扫描确认 DEVS(0x00110019, 80) 返回 0x50 且 0x00000000 != UNSUPPORTED，
#   说明这是 BIOS 真正实现的通道（Windows 版 AsusFanControl.exe 走的也是 WMI）。
#
#   本脚本用两种方式判定"到底有没有生效"：
#     A. 听觉：0% 与 100% 之间切换（脚本会提示你听）
#     B. 热力学：让 CPU 满载升温，分别用 0 和 100 跑同样时长，比较温度斜率
#   同时打印 EC RAM 的差异，找出真正的风扇转速寄存器。
set -uo pipefail

LOG="/tmp/fan-control-test-$(date +%H%M%S).log"
: > "$LOG"; chmod 644 "$LOG"; exec > >(tee -a "$LOG") 2>&1

hr() { printf '\n\033[1m===== %s =====\033[0m\n' "$*"; }
ok() { printf '  \033[32m✓\033[0m %s\n' "$*"; }
no() { printf '  \033[31m✗\033[0m %s\n' "$*"; }
inf() { printf '  \033[36m·\033[0m %s\n' "$*"; }

[ "$(id -u)" = 0 ] || { echo "请用 sudo 运行: sudo bash $0"; exit 1; }
D=/sys/kernel/debug/asus-nb-wmi
EC=/sys/kernel/debug/ec/ec0/io
DEVID_MAIN=0x00110019     # DSDT: WMNB(0x00110019, x) -> FANL(x)
DEVID_ALT=0x0011001A

# --- 确保接口就绪 -----------------------------------------------------------
mountpoint -q /sys/kernel/debug || mount -t debugfs none /sys/kernel/debug
modprobe ec_sys write_support=1 2>/dev/null
[ -d "$D" ] || { no "找不到 $D（asus-wmi debugfs）"; exit 1; }
[ -e "$EC" ] && HAVE_EC=1 || HAVE_EC=0

# --- 停掉可能干扰的守护进程 -------------------------------------------------
if systemctl is-active --quiet asusfan 2>/dev/null; then
  inf "暂停 asusfan 服务（避免它同时写风扇）"
  systemctl stop asusfan
fi
pkill -f asusfan-daemon 2>/dev/null && inf "已停止残留守护进程"

# --- 底层操作 ---------------------------------------------------------------
set_dev() { printf '0x53564544' > "$D/method_id"; printf '%s' "$1" > "$D/dev_id"; printf '%s' "$2" > "$D/ctrl_param"; }
do_devs() { set_dev "$1" "$2"; cat "$D/calls" 2>/dev/null; cat "$D/devs" 2>/dev/null; :; }

# 用 python 精确读取返回值（call 节点）
devs_call() {
  python3 - "$1" "$2" <<'PY'
import os, re, sys
D='/sys/kernel/debug/asus-nb-wmi'
did, param = int(sys.argv[1],0), sys.argv[2]
open(D+'/method_id','w').write('0x53564544')
open(D+'/dev_id','w').write(f'0x{did:08X}')
open(D+'/ctrl_param','w').write(param)
txt = open(D+'/call').read()
m = re.search(r'=\s*(0x[0-9a-fA-F]+|\d+)', txt)
print(m.group(1) if m else 'None')
PY
}

ec_snapshot() {  # 打印整个 256 字节，便于 diff
  [ "$HAVE_EC" = 1 ] || return 0
  python3 -c "
d=open('$EC','rb').read()
print(' '.join(f'{b:02x}' for b in d))"
}

temp_now() {  # k10temp Tctl
  for h in /sys/class/hwmon/hwmon*; do
    [ "$(cat $h/name 2>/dev/null)" = k10temp ] && { awk '{printf "%.1f", $1/1000}' "$h/temp1_input"; return; }
  done
  echo "?"
}

# ===========================================================================
hr "1. 通道可用性"
inf "DEVS(0x00110019, x) 返回值（0xFFFFFFFE = BIOS 未实现）"
for v in 0 50 100; do
  r=$(devs_call $DEVID_MAIN $v)
  printf '    DEVS(0x%08X, %3d) = %s\n' $DEVID_MAIN $v "$r"
done
r_alt=$(devs_call $DEVID_ALT 100)
printf '    DEVS(0x%08X, 100) = %s   (备用通道)\n' $DEVID_ALT "$r_alt"

hr "2. EC 寄存器前后对比（找真正的转速寄存器）"
if [ "$HAVE_EC" = 1 ]; then
  devs_call $DEVID_MAIN 0 >/dev/null; sleep 2; S0=$(ec_snapshot)
  devs_call $DEVID_MAIN 100 >/dev/null; sleep 2; S1=$(ec_snapshot)
  python3 - "$S0" "$S1" <<'PY'
import sys
a=[int(x,16) for x in sys.argv[1].split()]
b=[int(x,16) for x in sys.argv[2].split()]
print("    写入 0 → 100 后发生变化的 EC 偏移:")
found=False
for i,(x,y) in enumerate(zip(a,b)):
    if x!=y:
        found=True
        print(f"      0x{i:02x}: {x:3d} (0x{x:02x})  →  {y:3d} (0x{y:02x})    [16位小端: {x|(a[i+1]<<8) if i+1<len(a) else 0} → {y|(b[i+1]<<8) if i+1<len(b) else 0}]")
if not found:
    print("      （没有任何 EC 字节变化 → 说明该通道不经 EC，或需要更长时间生效）")
PY
else
  inf "EC debugfs 不可用，跳过"
fi

hr "3. 听觉测试：0% → 100% → 0%（每档 4 秒）"
echo "  ---------------------------------------------------------"
for v in $DEVID_MAIN; do
  for p in 0 100 0; do
    echo "  >>> 现在设置 $( [ $p = 0 ] && echo '最低档 (0)' || echo '最高档 (100)' ) —— 请听风扇声音"
    devs_call $v $p >/dev/null; sleep 4
  done
done
echo "  ---------------------------------------------------------"
echo "  如果 0 和 100 之间声音有明显区别 → 通道有效，问题解决"

hr "4. 热力学测试（可选，更客观，约 40 秒）"
read -r -p "  按 Enter 开始（Ctrl-C 跳过）：" _ 2>/dev/null || true
# 找一个能压满 CPU 的命令
STRESS=""
for c in "stress-ng --cpu 0 -t 20" "yes > /dev/null"; do
  command -v ${c%% *} >/dev/null 2>&1 && { STRESS="$c"; break; }
done
if [ -z "$STRESS" ]; then
  inf "没有 stress-ng，用 16 个 yes 进程代替"
  STRESS="yes"
fi

run_load() {   # $1 = 风扇档位
  local p=$1
  devs_call $DEVID_MAIN $p >/dev/null
  local t0 t1
  t0=$(temp_now)
  # 起负载
  local pids=()
  if [ "$STRESS" = "yes" ]; then
    for _ in $(seq 1 16); do yes > /dev/null & pids+=($!); done
  else
    $STRESS > /dev/null 2>&1 & pids+=($!)
  fi
  sleep 20
  t1=$(temp_now)
  for pid in "${pids[@]}"; do kill "$pid" 2>/dev/null; done
  wait 2>/dev/null
  python3 -c "print(f'    {$( [ $p = 0 ] && echo '最低档 0' || echo '最高档 100' )}: 起始 ${t0}°C → 20 秒后 ${t1}°C   升温 $(python3 -c "print(f'{float('${t1}')-float('${t0}'):+.1f}')" 2>/dev/null || echo '?')°C')"
}

echo "  温度采样中（两次各 20 秒满载）..."
T_LOW_START=$(temp_now); run_load 0; T_LOW_END=$(temp_now)
sleep 5
T_HI_START=$(temp_now);  run_load 100; T_HI_END=$(temp_now)
python3 - <<PY
lo_s, lo_e = $T_LOW_START, $T_LOW_END
hi_s, hi_e = $T_HI_START, $T_HI_END
print(f"    风扇 0  : {lo_s:.1f}°C → {lo_e:.1f}°C   升温 {lo_e-lo_s:+.1f}°C")
print(f"    风扇 100: {hi_s:.1f}°C → {hi_e:.1f}°C   升温 {hi_e-hi_s:+.1f}°C")
d = (lo_e-lo_s) - (hi_e-hi_s)
print(f"    温差差值 = {d:+.1f}°C  →  {'风扇 100 明显更凉：通道有效 ✓' if d > 1.5 else ('差异不明显，通道可能无效或温度未达稳态' )}")
PY

hr "5. 恢复"
devs_call $DEVID_MAIN 0 >/dev/null && ok "已写 0 档（交还 EC 自动）"
if systemctl is-enabled --quiet asusfan 2>/dev/null; then
  systemctl start asusfan && ok "已重启 asusfan 服务"
fi

hr "结论提示"
cat <<'EOF'
  * 若第 3 步听觉有明显区别，或第 4 步温差差值 > 1.5°C：
      → DEVS(0x00110019) 就是正确的控制通道，应把 asusfan 的 wmi 后端 dev_id 改成 0x00110019
  * 若第 2 步打印出某个 EC 偏移随档位变化（尤其值在 0-255 的）：
      → 那就是真正的转速寄存器，可用来做 RPM 回读
  * 若第 3、4 步都没区别：
      → 该 BIOS 没有对 Linux 暴露可写风扇接口，需要转向其它方案（如 asusctl 风格的 fan_curve、或接受只读）
EOF
echo
echo "  本次日志: $LOG"
