#!/usr/bin/env bash
# asusfan-probe.sh — 华硕笔记本风扇/温度接口探测（只读，安全）
#
# 用法:
#   bash asusfan-probe.sh                  # 只读探测
#   sudo bash asusfan-probe.sh --write-test # 额外做一次 "写 40% -> 验证 -> 恢复自动" 的实写测试
#
# 输出同时写入脚本同目录的 asusfan-probe-report.txt

set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
OUT="$HERE/asusfan-probe-report.txt"
WRITE_TEST=0
[ "${1:-}" = "--write-test" ] && WRITE_TEST=1

exec > >(tee "$OUT") 2>&1

hr() { printf '\n===== %s =====\n' "$*"; }
kv() { printf '  %-30s %s\n' "$1" "$2"; }
rd() { cat "$1" 2>/dev/null || echo "(不可读)"; }

IS_ROOT=0; [ "$(id -u)" = 0 ] && IS_ROOT=1
PWM_FOUND=0
ASUS_HWMON=""

# ---------------------------------------------------------------------------
hr "0. 环境"
kv "日期" "$(date -Is)"
kv "内核" "$(uname -r)"
kv "发行版" "$( (. /etc/os-release 2>/dev/null && echo "$PRETTY_NAME") || echo unknown )"
kv "当前用户" "$(id -un) (uid=$(id -u), root=$IS_ROOT)"
kv "python3" "$(python3 -V 2>&1 || echo 缺失)"

hr "1. 机型识别"
for f in sys_vendor product_name product_version board_name board_version bios_version bios_date chassis_type; do
  kv "$f" "$(rd /sys/class/dmi/id/$f)"
done
MODEL="$(rd /sys/class/dmi/id/product_name)"

hr "2. 内核模块"
MODS="$(lsmod 2>/dev/null | awk 'NR>1{print $1}')"
for m in asus_wmi asus_nb_wmi asus_armoury asus_ec_sensors asus_wmi_sensors acpi_call ec_sys wmi_bmof k10temp nct6775; do
  if echo "$MODS" | grep -qx "$m"; then
    kv "$m" "已加载"
  elif find "/lib/modules/$(uname -r)" -name "${m}.ko*" 2>/dev/null | grep -q .; then
    kv "$m" "未加载(模块存在)"
  else
    kv "$m" "不存在"
  fi
done

hr "3. hwmon 设备总览"
for d in /sys/class/hwmon/hwmon*; do
  [ -d "$d" ] || continue
  n="$(rd "$d/name")"
  printf '  -- %s  name=%s\n' "$d" "$n"
  ls "$d" 2>/dev/null | grep -E '^(temp|fan|pwm)' | tr '\n' ' ' | sed 's/^/       /'
  echo
done

hr "4. 可读温度（普通用户即可）"
found_temp=0
for d in /sys/class/hwmon/hwmon*; do
  [ -d "$d" ] || continue
  n="$(rd "$d/name")"
  for t in "$d"/temp*_input; do
    [ -f "$t" ] || continue
    v="$(cat "$t" 2>/dev/null)" || continue
    case "$v" in ''|*[!0-9-]*) continue;; esac
    found_temp=1
    printf '  %-10s %-16s %-42s %.1f °C\n' "$n" "$(basename "$t")" "$t" "$(awk -v x="$v" 'BEGIN{print x/1000}')"
  done
done
for z in /sys/class/thermal/thermal_zone*; do
  [ -d "$z" ] || continue
  printf '  %-10s %-16s %-42s %.1f °C\n' "thermal" "$(basename "$z")" "type=$(rd "$z/type")" "$(awk -v x="$(rd "$z/temp")" 'BEGIN{print x/1000}')"
done
[ "$found_temp" = 0 ] && echo "  (未找到 temp*_input)"

hr "5. 路线 A：标准 hwmon pwm 是否可写"
for d in /sys/class/hwmon/hwmon*; do
  [ -d "$d" ] || continue
  for p in "$d"/pwm[0-9]; do
    [ -e "$p" ] || continue
    PWM_FOUND=1
    printf '  %s\n' "$p"
    ls -l "$p" "$d"/pwm*_enable 2>/dev/null | sed 's/^/     /'
    printf '     pwm 当前值 = %s\n' "$(rd "$p")"
  done
  for fi_ in "$d"/fan*_input; do
    [ -e "$fi_" ] || continue
    printf '  %s = %s (RPM)\n' "$fi_" "$(rd "$fi_")"
  done
done
[ "$PWM_FOUND" = 0 ] && echo "  未发现任何 pwm[0-9]（华硕 Zenbook/Vivobook 等消费级机型在 Linux 下常见结果）"

hr "6. 路线 B：asus-wmi 平台属性"
for p in /sys/devices/platform/asus-nb-wmi /sys/devices/platform/asus-nb-wmi/hwmon/hwmon*; do
  [ -d "$p" ] || continue
  echo "  -- $p"
  ls "$p" 2>/dev/null | sed 's/^/     /'
  case "$(rd "$p/name")" in asus) ASUS_HWMON="$p";; esac
done
echo "  hwmon 名称为 asus 的目录: ${ASUS_HWMON:-无}"
for f in fan_boost_mode throttle_thermal_policy cpufv; do
  p="/sys/devices/platform/asus-nb-wmi/$f"
  [ -e "$p" ] && kv "$p" "$(rd "$p")"
done
echo "  -- platform_profile（quiet/balanced/performance）"
for f in /sys/devices/platform/asus-nb-wmi/platform-profile/*/choices \
         /sys/devices/platform/asus-nb-wmi/platform-profile/*/profile; do
  [ -e "$f" ] && kv "$f" "$(rd "$f")"
done

hr "7. firmware-attributes / asus-armoury"
FA=/sys/class/firmware-attributes/asus-armoury
if [ -d "$FA" ]; then
  find "$FA" -maxdepth 2 2>/dev/null | sed 's/^/  /'
  echo "  (attributes 目录下若只有 pending_reboot = BIOS 未提供可调项)"
else
  echo "  不存在"
fi

hr "8. ACPI / WMI 设备"
echo "  -- 华硕相关 ACPI 设备"
for d in /sys/bus/acpi/devices/*; do
  b="$(basename "$d")"
  case "$b" in
    ASUS*|ATK*|PNP0C14*) kv "$b" "uid=$(rd "$d/uid") path=$(rd "$d/path")";;
  esac
done
echo "  -- WMI GUID（asus-wmi 用 97845ED0-...-0800200C9A66）"
for d in /sys/bus/wmi/devices/*; do
  [ -d "$d" ] || continue
  printf '     %-48s %s\n' "$(basename "$d")" "$(rd "$d/modalias")"
done

hr "9. 工具与内核调试接口"
for t in sensors asusctl nbfc ec_probe iasl acpidump; do
  printf '  %-10s: %s\n' "$t" "$(command -v "$t" 2>/dev/null || echo 未安装)"
done
if [ -e /proc/acpi/call ]; then kv "/proc/acpi/call" "存在（acpi_call 已加载）"; else kv "/proc/acpi/call" "不存在（acpi_call 未装/未加载）"; fi
if [ -e /dev/ec ]; then
  kv "/dev/ec" "存在（write_support=$(rd /sys/module/ec_sys/parameters/write_support)）"
else
  kv "/dev/ec" "不存在（ec_sys 未加载）"
fi
if [ -d /sys/kernel/debug/asus-wmi ]; then
  kv "/sys/kernel/debug/asus-wmi" "存在（可直接调 DEVS/DSTS）"
else
  kv "/sys/kernel/debug/asus-wmi" "未挂载（mount -t debugfs none /sys/kernel/debug 后可启用）"
fi

hr "10. ACPI 表与日志"
echo "  tables: $(ls /sys/firmware/acpi/tables/ 2>/dev/null | tr '\n' ' ')"
dmesg 2>/dev/null | grep -iE 'asus|wmi|fan|thermal' | tail -20 | sed 's/^/  /' || echo "  (dmesg 不可读)"

hr "11. 关键判定：WMI DEVS 风扇接口是否存在（Windows 版同源）"
DEVID_FAN_CTRL_OLD=0x00110012  # ASUS_WMI_DEVID_FAN_CTRL（已废弃，部分机型风扇走这里）
DEVID_FAN_CTRL=0x00110013      # ASUS_WMI_DEVID_CPU_FAN_CTRL（Windows 版 --set-fan-speeds 同源）
DEVID_GPU_FAN=0x00110014       # ASUS_WMI_DEVID_GPU_FAN_CTRL
DEVID_MID_FAN=0x00110031       # ASUS_WMI_DEVID_MID_FAN_CTRL
DEVID_FAN_CURVE=0x00110024     # ASUS_WMI_DEVID_CPU_FAN_CURVE (ROG/AGFN)
DEVID_FAN_BOOST=0x00110018     # ASUS_WMI_DEVID_FAN_BOOST_MODE

# debugfs 可能被"叠加挂载"（mount -t debugfs none /sys/kernel/debug 会在已有挂载上再盖一层，
# 把真实 debugfs 的内容全部遮住）。这里先把多余层卸掉，只保留内核自己挂的那一层。
if [ "$IS_ROOT" = 1 ]; then
  n=0
  while [ "$(awk '$5=="/sys/kernel/debug" && $3=="debugfs"' /proc/self/mountinfo 2>/dev/null | wc -l)" -gt 1 ] && [ $n -lt 10 ]; do
    umount /sys/kernel/debug 2>/dev/null || break
    n=$((n + 1))
  done
  [ $n -gt 0 ] && echo "  (已卸掉 $n 层叠加的 debugfs 挂载，恢复真实 debugfs 视图)"
  if [ "$IS_ROOT" = 1 ] && [ ! -d /sys/kernel/debug/asus-wmi ] && [ ! -d /sys/kernel/debug/acpi ]; then
    mount -t debugfs none /sys/kernel/debug 2>/dev/null
  fi
  echo "  /sys/kernel/debug 现有挂载层数: $(awk '$5=="/sys/kernel/debug" && $3=="debugfs"' /proc/self/mountinfo 2>/dev/null | wc -l)"
  echo "  /sys/kernel/debug 顶层: $(ls /sys/kernel/debug 2>/dev/null | tr '\n' ' ')"
fi

if [ "$IS_ROOT" = 1 ] && [ -d /sys/kernel/debug/asus-wmi ]; then
  echo "  节点: $(ls /sys/kernel/debug/asus-wmi | tr '\n' ' ')"
  for id in $DEVID_FAN_CTRL $DEVID_FAN_CTRL_OLD $DEVID_GPU_FAN $DEVID_MID_FAN $DEVID_FAN_CURVE $DEVID_FAN_BOOST; do
    printf '  DSTS(0x%08X) = ' "$id"
    printf '0x%08X' "$id" > /sys/kernel/debug/asus-wmi/dev_id 2>/dev/null
    out="$(cat /sys/kernel/debug/asus-wmi/dsts 2>/dev/null | tr -d '\n')"
    printf '%s' "$out"
    case "$out" in
      *0x1000[0-9a-fA-F]|*0x1[0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F]) printf '   <- presence bit 已置位，支持\n';;
      *fffffffe*|*FFFFFFFE*) printf '   <- UNSUPPORTED，BIOS 未实现\n';;
      *) printf '\n';;
    esac
  done
  echo "  说明: 返回值含 0x00010000(presence bit) 即该功能受支持;"
  echo "        0xFFFFFFFE / 无 presence bit = BIOS 未实现该方法。"
  echo "  内核判定链: asus_wmi_dev_is_present(CPU_FAN_CTRL=0x00110013) → SPEC83;"
  echo "             否则 asus_wmi_has_agfn_fan() → AGFN; 都不成立 = NONE(本机即如此)"
elif [ "$IS_ROOT" != 1 ]; then
  echo "  需要 root，跳过。请执行: sudo bash $0"
else
  echo "  debugfs 仍不可用。备用方案：装 acpi_call 后走 /proc/acpi/call。"
fi

if [ "$WRITE_TEST" = 1 ]; then
  hr "12. 实写测试：40% -> 恢复自动"
  if [ "$IS_ROOT" != 1 ]; then
    echo "  需要 root，跳过"
  elif [ ! -d /sys/kernel/debug/asus-wmi ]; then
    mount -t debugfs none /sys/kernel/debug 2>/dev/null
  fi
  if [ "$IS_ROOT" = 1 ] && [ -d /sys/kernel/debug/asus-wmi ]; then
    # 依次尝试 0x00110013(CPU_FAN_CTRL) 与 0x00110012(旧 FAN_CTRL)，哪个有反应就是哪个
    for id in $DEVID_FAN_CTRL $DEVID_FAN_CTRL_OLD; do
      printf '0x%08X' "$id" > /sys/kernel/debug/asus-wmi/dev_id
      echo "  --- dev_id=0x$(printf '%08X' $id) ---"
      printf '40' > /sys/kernel/debug/asus-wmi/ctrl_param
      echo "    DEVS(..., 40) -> $(cat /sys/kernel/debug/asus-wmi/devs 2>/dev/null)"
      sleep 3
      printf '0' > /sys/kernel/debug/asus-wmi/ctrl_param
      echo "    DEVS(..., 0=自动) -> $(cat /sys/kernel/debug/asus-wmi/devs 2>/dev/null)"
    done
    echo "  判读: 若某个 id 的返回值不是 0xFFFFFFFE，且写 40 时风扇声音明显变化"
    echo "        -> 路线 C 成立，把该 dev_id 填进 config.ini 的 wmi_dev_ids 首位。"
  else
    echo "  debugfs 仍不可用，跳过"
  fi
fi

hr "结论"
printf '  机型: %s\n' "$MODEL"
printf '  路线 A (hwmon pwm1): %s\n' "$([ "$PWM_FOUND" = 1 ] && echo '发现 pwm 节点 → 首选' || echo '无 → 走 B/C/D')"
printf '  路线 B (asus-wmi pwm1): %s\n' "$([ -n "$ASUS_HWMON" ] && echo '存在 asus hwmon → 检查其中是否有 pwm1' || echo '无 asus hwmon 属性 → 内核未暴露')"
cat <<'EOF'

  路线优先级（按本报告第 11/12 节结果定）:
    A. /sys/class/hwmon/*/pwm1 可写           -> 最简，写 0-255
    B. asus-wmi 注册的 pwm1 / fan_boost_mode  -> 需内核识别 fan_type（ROG/TUF 常见）
    C. ATK WMI DEVS 直调（与 Windows 版同源）-> debugfs 或 acpi_call 写 DEVS(0x00110013, %)
    D. EC 直写（nbfc-linux profile）          -> ec_sys + 寄存器偏移，最后手段，风险最高
EOF
echo
echo "  报告已保存: $OUT"
