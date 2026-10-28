# asusfanctl — 华硕笔记本风扇控制（Arch Linux）

对齐 Windows 侧 `AsusFanControl.exe` + AutoHotkey 方案的功能：
读温度 / 读转速 / 写转速 / 手动档位 / 温控曲线 / 智能安静倍率 / 快散叠加 /
高温兜底（滞回）/ CLI / journald 可观测 / systemd 常驻 / 一键回退。

---

## 1. 本机硬件实测结论（已在这台机器上跑过）

| 项目 | 实测值 |
|---|---|
| 机型 | ASUSTeK **Zenbook UM5302TA**（Zenbook S 13 OLED, 2022） |
| 主板 / BIOS | UM5302TA / UM5302TA.313 (2024-09-10) |
| CPU / GPU | AMD Ryzen 7 6800U (Rembrandt) / Radeon 680M 集显 |
| 系统 | Arch Linux，内核 7.2.9-arch1-1 |
| 内核模块 | `asus_wmi`、`asus_nb_wmi`、`asus_armoury` **已加载** |
| 华硕 WMI ACPI 设备 | `PNP0C14:00` = `\_SB_.ATKD` (uid=`ATK`)、`ASUS2018:00` = `\_SB_.ASUP` |
| WMI GUID | `97845ED0-…-0800200C9A66`（asus-wmi 用）、`0B3CBB35-…`（asus-armoury 用） |
| **hwmon pwm / fan** | **完全没有**。`/sys/class/hwmon/hwmon5`(name=asus) 下只有 `name`，没有 `pwm1`/`fan1_input` |
| asus-wmi 平台属性 | 只有 `throttle_thermal_policy`、`platform_profile`(quiet/balanced/performance)、`cpufv` |
| firmware-attributes | `asus-armoury` 存在但 `attributes/` 为空（BIOS 未提供可调项） |
| 温度源（普通用户可读） | `k10temp`(Tctl, CPU)、`amdgpu`(edge)、`nvme`、`acpitz`、`mt7921_phy0` |
| acpi_call / ec_sys | 都未加载（`acpi_call.ko` 不在内核里，需 AUR/DKMS） |

### 结论：为什么 Linux 下"看起来不能调风扇"

内核驱动 `asus-wmi.c` 只在识别出风扇控制类型后才注册 hwmon 属性：

* `FAN_TYPE_AGFN` → 暴露 `pwm1`（ROG 机型，走 `AGFN` ACPI 方法）
* `FAN_TYPE_SPEC83` → 暴露 `fan_boost_mode` 与老式 `DEVS(0x00110013, 0..100)`
* 两种都识别不到 → `FAN_TYPE_NONE`，hwmon 里只剩一个 `name`

这台机器正是 `FAN_TYPE_NONE`：驱动认为"没有可写的风扇接口"。
而 Windows 侧能用，是因为 `AsusFanControl.exe` 直接调用了 **ATK WMI 的 DEVS 方法**
（`dev_id = 0x00110013 (CPU_FAN_CTRL)`，`ctrl_param = 0..100`）——驱动认识这个方法，
只是不肯把它暴露成 sysfs。`_SB.ATKD` 设备在（uid=ATK，说明方法号是 `DSTS` 而非 `DCTS`），
所以 **有相当概率 DEVS 本身是通的，只是内核没给接口**。

> 判定这一步必须 root。请先跑：
> ```bash
> sudo bash asusfan-probe.sh --write-test
> ```
> 它会打印 `DSTS(0x00110013/14/31)` 的返回值并做一次"写 40% → 恢复自动"的实写测试。
> 看到 presence bit（`0x00010000`）或风扇声音变化 → 路线 C 成立。

---

## 2. 三条技术路线的取舍

| 路线 | 适用条件 | 本机结论 |
|---|---|---|
| **A. `hwmon` pwm1**（`fancontrol` / 自写守护） | `/sys/class/hwmon/*/pwm1` 存在且可写 | ❌ 没有 pwm 节点，本机不可用 |
| **B. `asusctl` / `asusd`**（[asusctl](https://github.com/OpenGamingCollective/asusctl)） | 需要 ROG/TUF 的 ACPI 风扇曲线接口（`ASUS_WMI_DEVID_CPU_FAN_CURVE`），且 `asus-armoury` 的 `firmware-attributes` 里出现 `fan_curve` 属性 | ❌ 本机 `attributes/` 为空、无 fan_curve；asusctl 对 Zenbook 消费级机型不提供风扇曲线。**不建议装**（它还会引入 udev/daemon 一套东西） |
| **C. ATK WMI `DEVS` 直调**（与 Windows 版同源） | `_SB.ATKD` 存在（✅ 本机有），DEVS 对 `0x00110013` 有响应 | ✅ **首选**。两种实现：`/sys/kernel/debug/asus-wmi`（零依赖）或 `acpi_call` |
| **D. EC 直写**（[nbfc-linux](https://github.com/nbfc-linux/nbfc-linux)） | 需要**本机型专用 profile**（EC 寄存器地址 + 值表） | ⚠️ 该机型没有现成 profile，EC 数据也无法非 root 盲读；属于最后手段，风险最高（写错 EC 寄存器可能让键盘/电池/风扇异常）。仅当 C 失败再考虑 |

**推荐：路线 C。** `asusfanctl` 就是按这个实现的，并把 A/B/D 作为可插拔后端保留。

---

## 3. 文件清单

| 文件 | 说明 |
|---|---|
| [asusfan-probe.sh](asusfan-probe.sh) | 只读硬件探测 + `--write-test` 实写验证，输出 `asusfan-probe-report.txt` |
| [asusfanctl.py](asusfanctl.py) | 守护进程（全部逻辑、可插拔后端、CLI、控制 socket） |
| [asusfanctl](asusfanctl) | CLI 薄封装 |
| [config.ini](config.ini) | 配置（结构对齐 Windows 侧 `[General]` + `[Curve]`，新增 `[Smart]`/`[Fallback]`/`[Backend]`） |
| [systemd/asusfanctl.service](systemd/asusfanctl.service) | 常驻服务（自动挂 debugfs、退出时交还自动控制） |
| [systemd/modules-load.d-asusfanctl.conf](systemd/modules-load.d-asusfanctl.conf) | 开机加载 asus_wmi |
| [systemd/modprobe.d-asusfanctl.conf](systemd/modprobe.d-asusfanctl.conf) | 可选：`ec_sys write_support=1` |
| [install.sh](install.sh) | 一键安装 |

---

## 4. 快速开始

```bash
# 1) 探测（只读）
bash asusfan-probe.sh

# 2) 关键验证：需要 root，会做一次 40% 实写并立即恢复自动
sudo bash asusfan-probe.sh --write-test

# 3) 无副作用试跑：只计算不写硬件
sudo mount -t debugfs none /sys/kernel/debug
python3 asusfanctl.py -c config.ini --dry-run once
python3 asusfanctl.py -c config.ini probe

# 4) 安装 + 常驻
sudo bash install.sh --enable
journalctl -u asusfanctl -f
```

运行期控制（无需重启服务）：

```bash
asusfanctl status          # 温度 / 转速 / 当前模式 / 曲线 / 后端
asusfanctl mode smart      # off | manual | curve | smart
asusfanctl levels          # 列出档位
asusfanctl level 3         # 手动档位（默认 0:30 1:45 2:60 3:80 4:100）
asusfanctl speed 60        # 手动 60%
asusfanctl reload          # 重载 /etc/asusfanctl/config.ini（也可 systemctl reload asusfanctl）
asusfanctl mode off        # 立刻回到"不控制"
asusfanctl quit            # 停止守护进程（退出时会写回自动模式）
```

---

## 5. 配置说明（`/etc/asusfanctl/config.ini`）

完全复用 Windows 侧的结构，行尾 `#` 注释可以随便写。

```ini
[General]
interval_ms = 5000      ; 轮询周期
tolerance   = 3         ; 转速变化小于该值就不下发命令
mode        = smart     ; off | manual | curve | smart
cpu_sensor  = auto      ; auto/k10temp/... 或完整路径

[Curve]                 ; 段数随意，上限可省略表示 ∞
seg0 = 0-30  = 30
seg1 = 30-45 = 45
seg2 = 45-60 = 60
seg3 = 60-80 = 80
seg4 = 80-   = 100

[Smart]                 ; 智能安静
quiet_multiplier = 0.50 ; 安静倍速
fast_multiplier  = 1.20 ; 快散倍速（允许 <1）
fast_duration_s  = 120  ; 快散持续
heat_window_s    = 180  ; 升温滑窗
heat_threshold_c = 3.0  ; 滑窗内累计升温阈值

[Fallback]              ; 高温兜底（滞回）
enabled = false         ; 建议验证稳定后改 true
high_c  = 85            ; ≥ 85 → 锁 fallback 转速
low_c   = 75            ; ≤ 75 → 解除
percent = 100
sensor_fail_count = 3   ; 连续读温失败次数也触发兜底

[Backend]
order = hwmon, wmi, acpi_call, none
wmi_dev_ids = 0x00110013, 0x00110014, 0x00110031
```

决策顺序（每个周期）：**读温 → 兜底检查（滞回）→ 曲线查表 → 智能倍率 → 容差比较 → 写风扇**。

---

## 6. 后端原理

**`wmi-debugfs`（本机首选，零依赖）**
驱动在 debugfs 里留了直通节点，等价于内核替我们拼好 WMI 调用：

```bash
# DSTS: 读功能状态（presence bit 0x00010000 = 支持）
echo 0x00110013 > /sys/kernel/debug/asus-wmi/dev_id
cat /sys/kernel/debug/asus-wmi/dsts

# DEVS: 写风扇（0..100；0 = 交还自动）
echo 0x00110013 > /sys/kernel/debug/asus-wmi/dev_id
echo 45          > /sys/kernel/debug/asus-wmi/ctrl_param
cat /sys/kernel/debug/asus-wmi/devs
```

守护进程正是这么做的（带互斥锁），所以**不需要装 acpi_call，也不需要打内核补丁**。
要求内核编译了 `CONFIG_ACPI_DEBUG_FS`（Arch 官方内核默认有，本机 `mount -t debugfs` 即可）。

**`hwmon`**：若哪天换了 ROG/TUF 机型，或是内核后续版本给这台机器加了 `fan_type` 识别，
只要 `pwm1` 可写，`order` 里的 `hwmon` 会自动优先接管，配置不用改。

**`acpi_call`**：内核没开 debugfs 时的备用。需要 AUR 的 `acpi_call-dkms` + `linux-headers`，
并在 `[Backend] acpi_call_aml` 里填实测可用的 AML 模板（默认留空=不启用）。

**`none`**：任何后端都不可用时进入只读监视模式，**绝不写硬件**，日志照常输出温度。

---

## 7. 风险与安全设计

* **会不会烧硬件**：写值范围被硬性夹在 0..100（hwmon 后端换算到 0..255），
  且只有在 `DSTS` 报告功能存在时才写。EC 直写（路线 D）风险最高，
  本项目**没有**实现自动 EC 写，需要你确认寄存器偏移后自己扩展。
* **厂商保护**：EC/BIOS 仍有自己的温度保护与最低转速下限，写 0 通常等于"交还自动"
  而不是"停转"；但不要把 0 当成日常设置。
* **温度读不到**：连续 `sensor_fail_count` 次失败 → 若开了兜底则拉到 `percent`，
  否则保持上一次转速不动，并在日志里报错。
* **权限**：确实需要 root（sysfs pwm / debugfs / acpi_call 都是 root-only）。
  服务里做了 `ProtectSystem=full` + `ReadWritePaths=/sys /proc/acpi /run` 等收窄。
* **快速回退**：`asusfanctl mode off`、`systemctl stop asusfanctl`、
  或直接 `echo 0 > /sys/kernel/debug/asus-wmi/ctrl_param` 都能立刻交还 BIOS。
  守护进程在 SIGTERM/异常退出时都会调用后端 `set_auto()`。
* **不碰的东西**：不改 BIOS 设置、不装桌面插件、不用闭源/付费工具。

---

## 8. 还需要你确认/提供的

1. `sudo bash asusfan-probe.sh --write-test` 的输出（决定路线 C 是否真的能写）。
2. 若 C 不通，提供 `sudo asusfan-probe.sh` 里第 11 节的 `DSTS` 返回值，
   我们再决定是走 acpi_call AML、还是回到 nbfc-linux 的 EC 路线。
3. 你 Windows 侧 `AsusFanControl.exe --get-fan-speeds` 的返回值语义
   （是百分比还是"低/中/高"三档），用于校准 `read_percent()` 的解读。
