# 华硕笔记本风扇控制 · Windows 侧交接文档

> 交接对象：运行在 **Windows** 上的 AI 助手（DSH）
> 交接来源：在 **Linux（Arch）** 侧排查了数十轮的 DSH
> 目的：**在 Windows 上做一次决定性对照实验**，回答一个 Linux 侧无法回答的问题：
> **`AsusFanControl.exe` 到底有没有真正改变风扇转速？**

---

## 0. 一句话任务

请在 **Windows 上、机器已经热起来的状态下**，用数字（不是耳朵）验证：
`AsusFanControl.exe --set-fan-speeds=N` 是否真的改变了风扇转速。
**并把原始输出/结论回传给我。**

---

## 1. 硬件与软件环境

| 项 | 值 |
|---|---|
| 机型 | ASUSTeK **Zenbook UM5302TA**（Zenbook S 13 OLED 2022） |
| 主板 / BIOS | UM5302TA / **UM5302TA.313**（2024-09-10） |
| CPU / GPU | AMD **Ryzen 7 6800U**（Rembrandt）/ Radeon 680M 集显 |
| Windows 侧 | FS.ahk v2.0.0 + AsusFanControl.exe，位于 `E:\AsusFanControl\` |
| Windows 侧 Python | `C:\Users\Administrator\AppData\Local\Programs\Python`（已安装） |
| 现成工具 | **RWEverything**：`E:\图吧工具箱202305\tools\综合检测\RWEverything` |
| Linux 侧 | Arch Linux，内核 7.2.9，已装 asus-wmi / asus_armoury / ec_sys |

### Windows 侧目录清单（`E:\AsusFanControl\`）

```
AsusFanControl.exe      8.7 KB   .NET 控制台程序，CLI 入口
AsusFanControlGUI.exe  25.6 KB   .NET GUI
AsusWinIO64.dll         1.07 MB  ★ 真正干活的库（非 .NET，原生 x64）
PsExec.exe            716 KB     -s 以 SYSTEM 身份运行
FS.ahk                 56 KB     AutoHotkey v2 调度器（1680 行）
config.ini                       FS.ahk 的配置
```

---

## 2. Windows 侧的调用链（已确认）

```
FS.ahk（调度器）
  ├─ 写档位:  schtasks /change /tn "AsusFanSet" /tr "AsusFanControl.exe --set-fan-speeds=N"
  │           schtasks /run    /tn "AsusFanSet"        ← 任务以 /ru SYSTEM /rl HIGHEST 注册
  └─ 读状态:  PsExec.exe -accepteula -nobanner -s "AsusFanControl.exe" --get-cpu-temp
                                                        --get-fan-speeds
        ↓
AsusFanControl.exe（.NET）
  └─ P/Invoke → AsusWinIO64.dll
        ↓
AsusWinIO64.dll（原生 x64，1 MB）
  ├─ InitializeWinIo / ShutdownWinIo        初始化 WinIO 驱动
  ├─ HealthyTable_FanCounts                 风扇数量
  ├─ HealthyTable_FanRPM                    ★ 读转速（真实 RPM？）
  ├─ HealthyTable_SetFanIndex               选风扇
  ├─ HealthyTable_SetFanPwmDuty             ★ 写 PWM 占空比
  ├─ HealthyTable_SetFanTestMode            ★ 进入/退出"风扇测试模式"
  ├─ HealthyTable_GetFanTestMode
  ├─ HealthyTable_Read_Cpu_Temperature      读 CPU 温度
  ├─ Thermal_Read_Cpu_Temperature
  └─ WMICheckQuietFanSupport / WMIGetQuietFan / WMISetQuietFan
        ↓
      ASUS WMI / ACPI（DLL 内含 "DEVS"、"DSTS"、"DEVSE"、"DSTSE" 字符串）
```

### 关键点（**已用静态分析确认**）

1. **`FS.ahk` 本身不碰任何寄存器**，它只是 `schtasks` + `PsExec` 的调度器。
2. **`AsusWinIO64.dll` 的导出表里没有任何 EC 读写函数**（只有 `EC_ReadEcChipId` / `EC_ReadEcChipName` / `EC_ReadEcFwRev` / `EC_ReadProjectInformation` 这类信息读取）。
   → 所以风扇操作**必然经过 ASUS WMI**（`HealthyTable_Set*` 系列），而不是直接操作 EC 寄存器。
3. DLL 的字符串里同时存在 `DEVS` 和 `DSTS`，以及带 `E` 后缀的 `DEVSE` / `DSTSE`（可能是 extended 变体）。

---

## 3. Linux 侧已经确证的事实（请勿重复验证，直接采信）

以下都是**在 Linux 上以 root 身份**实测得到的，不是推测：

### 3.1 权限不是瓶颈

| 测试 | 结果 |
|---|---|
| 以 root 调用 ASUS WMI `DEVS(0x00110019, 0)` | = `0x0` |
| 以 root 调用 `DEVS(0x00110019, 50)` | = `0x32`（**参数原样回显**） |
| 以 root 调用 `DEVS(0x00110019, 100)` | = `0x64`（参数原样回显） |
| 写入后读 EC RAM[0x61] | 从 `0x00` → `0x64`（**值确实落进 EC 了**） |
| **但风扇转速无变化**（用户两次听觉实测 + 温度斜率实测） | **写入无效** |

→ 结论：**root 权限链已完全打通，卡点不是权限，是 `QFAN` 不是转速寄存器。**

### 3.2 穷举扫描结果

用 debugfs 的 `call` 节点（原始 WMI 调用）扫描了 `0x00110000-0x0011003F` 与 `0x00120000-0x0012001F` 共 96 个 dev_id：

```
DEVS(0x00110019, 80) = 0x00000050   ← 唯一有意义的两条之一
DEVS(0x0011001A, 80) = 0x00000000
其余全部 = 0xFFFFFFFE (UNSUPPORTED)
```

### 3.3 DSDT 反编译结果（`iasl -d` 得到）

ASUS WMI 的调度器是 `WMNB`，里面有分支：

```asl
If ((Local0 == 0x4C4E4146)) { Return (FANL (IIA0)) }        // 子功能 "FANL"
If ((IIA0 == 0x00110019))   { Return (FANL (IIA1)) }        // ← 就是上面那个有效通道
...
Method (FANL, 1, Serialized) {
    ^^PCI0.SBRG.EC0.QFAN = Arg0          // EC RAM 偏移 0x61
    ^^PCI0.SBRG.EC0.ECD2 (0x72, 0xB4)    // 通知 EC：EC66=0x72, EC62=0xB4
    Return (Arg0)
}
Method (GQFS, 0, NotSerialized) {        // 读
    Local0 = 0x00030000
    Local0 |= (^^PCI0.SBRG.EC0.QFAN & 0x0F)
    Return (Local0)
}
```

**`FANL` 是 DSDT 中唯一写风扇相关寄存器的 ACPI 方法**（其余对 EC 的写入都是键盘灯/传感器/电池）。

### 3.4 EC 字段表里的关键发现

EC RAM（偏移 0x61 起）的字段定义：

| 偏移 | 字段 | 含义 | DSDT 中的引用情况 |
|---|---|---|---|
| `0x10` bit0-4 | `OKF0`..`OKF4` | 风扇状态位 | **只有定义，零引用** |
| `0x10` bit5 | `GGTF` | ? | **只有定义，零引用** |
| `0x10` bit6 | **`FNSP`** | **Fan SPeed 标志** | **只有定义，零引用** |
| `0x10` bit7-9 | **`FNRV`** | **Fan RPM Value（3 bit，0..7）** | **只有定义，零引用** |
| `0x61` | `QFAN` | **Quiet** FAN（不是转速） | 仅 `FANL` 写、`GQFS` 读 |
| `0x63/0x64/0x65` | `TPSV/THOT/TCRT` | 温度阈值 | 未使用 |
| `0x73/0x74/0x75` | `TSHT/TSLT/TSSR` | 温度设置 | 未使用 |

其他 ECD2 命令（DSDT 里出现的全部）：
`ECD2(0x72,0xB1)`、`ECD2(0x72,0xB2)`、`ECD2(0x72,0xB3)`、`ECD2(0x72,0xB4)`、`ECD2(0xAB,Arg1)`

### 3.5 EC 里没有找到转速寄存器

用"满载升温 + 采集 EC 全部 256 字节 + 找滞后于温度的变化"的方法，**没有找到任何符合 RPM 特征的寄存器**：

- 温度寄存器：`0x70/0x71/0x72`（EC 自报 37/38/43°C，比 k10temp 低 10°C 左右）
- 随写入变化：`0x61`（QFAN）、`0x08`、`0xaf`（幅度都很小）
- **无 16 位小端 RPM 形态的联动字节**

### 3.6 温度上不去（这是之前所有测试失效的根本原因）

```
CPU 满载（16 核 100%，openssl 加热）：频率被压在 ~2000 MHz（上限 4769 MHz），Tctl 停在 50°C
切 platform_profile=performance + throttle_thermal_policy=1：
                                      频率升到 ~2550 MHz，Tctl 只到 55°C
```

→ **55°C 对这台机器来说风扇根本不需要转**。所以任何"调档位"的操作都观察不到效果 —— 不论 Linux 还是 Windows。

`throttle_thermal_policy` 与 `platform_profile` 的映射（Linux 侧读到的）：

| platform_profile | throttle_thermal_policy |
|---|---|
| quiet | 2（推测） |
| balanced | 0 |
| performance | 1 |

---

## 4. 需要 Windows 侧回答的核心问题

**`AsusFanControl.exe --set-fan-speeds=N` 是否真的改变了风扇转速？**

这个问题的答案会决定后续所有工作方向：

| 结论 | 含义 | 后续动作 |
|---|---|---|
| **确实能改变** | Windows 用了 Linux 侧不可用的机制 | 需要找出是哪个寄存器/哪次调用，然后在 Linux 照抄 |
| **不能改变** | Windows 上"有效"的只是 FS.ahk 的自动温控框架（曲线+快散+兜底） | Linux 侧已经完整移植了这套框架，项目可以收尾 |

---

## 5. 请在 Windows 上执行的实验

### 方案 A（推荐，客观，需要 Python）

我在 Linux 侧写好了探针脚本：**`win_fan_probe.py`**
（原文件路径：`/home/Hbuli/linux华硕风扇控制/tools-win/win_fan_probe.py`，需要拷到 Windows）

**步骤：**

1. 把 `win_fan_probe.py` 复制到 `E:\AsusFanControl\`（与 `AsusWinIO64.dll` 同目录）
2. **先热机**：跑几分钟压力测试 / 游戏 / 编译，让风扇已经明显在转
   （冷机状态下风扇本来就不转，测不出差异 —— 这是 Linux 侧踩过的坑）
3. 用**管理员身份**打开 PowerShell 或 CMD：
   ```
   cd E:\AsusFanControl
   python win_fan_probe.py
   ```
4. 把**完整输出**回传

脚本会：
- 调用 `InitializeWinIo()`
- 尝试读 `HealthyTable_FanCounts()` 和 `HealthyTable_FanRPM()`（多个参数签名都试）
- 依次写 `SetFanIndex(0)` → `SetFanPwmDuty(v)`，`v ∈ {0,25,50,75,100,150,200,255}`
- 每次写后读 RPM，**用数字判断是否变化**
- 结束恢复自动状态

**重点看两处：**
- `[3]` Windows 能否读到**非 0 且会变化的 RPM**
- `[5]` 写入 0 与 255 时 RPM 是否跟着变

### 方案 B（备选，纯听觉，30 秒）

如果 Python 环境有问题：

1. **先热机**（风扇已经在转）
2. FS.ahk 手动档位设 `10%`，等 15 秒，记住声音
3. 切 `100%`，等 15 秒，比较

### 方案 C（如果需要精确定位寄存器）

用现成的 **RWEverything**：

1. 热机后打开 RWEverything
2. 进入 **EC (Embedded Controller)** 视图
3. 读取 EC RAM `0x00-0xFF` 全表，导出为文件 `ec_before.txt`
4. 用 `AsusFanControl.exe --set-fan-speeds=10` 设低档，等 15 秒
5. 记录 EC RAM → `ec_low.txt`
6. `--set-fan-speeds=100` 设高档，等 15 秒
7. 记录 EC RAM → `ec_high.txt`
8. **回传这三份文件（或它们的差异部分）**

**判断依据：**
- 若 `ec_low` 与 `ec_high` 之间**只有 `0x61` 变化**且值 = 你设的档位 → 与 Linux 侧完全一致，说明 Windows 也走同一条无效通道
- 若**还有其他偏移发生变化**（尤其是新出现的、值域像 RPM 的字节）→ 那就是真正的转速寄存器，**请把偏移和值域告诉我**，我在 Linux 上照抄

---

## 6. 参考：Linux 侧已完成的成果

这些不需要 Windows 侧动手，只是让你了解上下文（避免重复劳动）：

| 文件 | 说明 |
|---|---|
| `/home/Hbuli/linux华硕风扇控制/asusfan-gui/` | 完整的 Linux 图形应用（GUI + 守护进程 + 配置 + systemd） |
| `.../asusfan/hw.py` | 硬件抽象层：hwmon / EC / WMI / acpi_call 自动探测 |
| `.../asusfan/engine.py` | 控制引擎：曲线、智能安静、快散、高温兜底（严格对齐 FS.ahk） |
| `.../tools/ec_hunt.py`、`ec_hunt2.py`、`fan_probe_thermal.py` | EC 寄存器反推工具 |
| `/home/Hbuli/linux华硕风扇控制/FS_ahk_behavioral_spec.md` | FS.ahk 全部 1680 行的逐行行为规格（73 KB，已完整提取） |

**FS.ahk 的控制逻辑已 100% 移植到 Linux 并测试通过**（曲线查表、安静/快散倍率、高温兜底滞回、容差比较、手动档位）。
如果 Windows 侧结论是"调档位无效"，那 Linux 侧项目就只差一件事：把"写转速"换成"切 `platform_profile`"。

---

## 7. 回传格式

请按下面格式回传，越简洁越好：

```markdown
## Windows 侧验证结果

### 实验方式
（A / B / C）

### 是否热机
（机器是否已经热起来、当时温度/风扇状态）

### 原始输出
（粘贴脚本输出或 RWEverything 的 EC 差异）

### 结论
- 调档位是否真的改变转速：是 / 否 / 无法判断
- 如果是：涉及哪个寄存器或调用？
- RPM 读数：有 / 无（值是多少）

### 其他观察
（异常、报错、和预期不符的地方）
```

---

## 8. 一句话总结给 Windows 侧 DSH

> 这台 UM5302TA 在 Linux 上已经被证明：**ASUS WMI 的风扇写入通道（`DEVS(0x00110019)` → `FANL` → EC `QFAN`）是通的，但写了转速不变**。
> 现在需要在 Windows 上确认 `AsusFanControl.exe` 是否同样无效。
> 请直接调用 `AsusWinIO64.dll` 的 `HealthyTable_FanRPM` / `SetFanPwmDuty` 读出**真实 RPM 数字**来回答，设备**务必先热机**。
