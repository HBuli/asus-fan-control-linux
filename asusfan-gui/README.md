# asusfan — 华硕笔记本风扇控制（Linux 图形版）

把 Windows 侧的 `AsusFanControl.exe` + AutoHotkey（FS.ahk v2.0.0）搬到了 Linux：
**图形控制窗口 + 自动温控 + 智能安静 + 高温兜底**，一份代码在多数 Linux 发行版上都能装。

> 逻辑不是"照感觉写的"：`FS.ahk` 全部 1680 行已被逐行提取成规格
> （见 [../FS_ahk_behavioral_spec.md](../FS_ahk_behavioral_spec.md)），本项目的控制语义与它逐条对齐。

---

## 1. 一分钟上手

```bash
cd asusfan-gui
sudo bash install.sh              # 安装（会打印硬件探测结果）
asusfan-gui                       # 打开图形控制窗口
```

想让风扇控制开机自启：

```bash
sudo systemctl enable --now asusfan
```

没有 tkinter 也能用（自动回退到零依赖的本地网页界面）：

```bash
sudo bash install.sh --tz         # 可选：装 tkinter 以启用原生窗口
asusfan-gui --web                 # 强制用网页界面
```

---

## 2. 架构

```
┌─────────────────────────┐        Unix socket         ┌──────────────────────────┐
│  asusfan-gui（普通用户）│  ───────────────────────▶  │  asusfan-daemon（root）  │
│  原生窗口 / 本地网页    │  ◀───────────────────────  │  轮询 + 决策 + 写硬件    │
└─────────────────────────┘      JSON 请求/状态         └──────────────────────────┘
                                                              │
                                                    ┌─────────┴─────────┐
                                                    │  asusfan.hw (HAL) │
                                                    │  hwmon/EC/WMI/AML │
                                                    └───────────────────┘
```

* **守护进程以 root 常驻**，只有它碰硬件；GUI 不需要 root（权限最小化）。
* 退出/异常/`systemctl stop` 都会调用 `set_auto()`，把风扇交还 BIOS/EC 自动控制。
* 单进程模式也支持：`sudo asusfan-daemon --gui`，等价于 Windows 版"整个程序都是管理员"的形态。

### 文件

| 文件 | 作用 |
|---|---|
| [asusfan/hw.py](asusfan/hw.py) | 硬件抽象层：自动探测可写后端 |
| [asusfan/engine.py](asusfan/engine.py) | 控制引擎：曲线、智能安静、快散、兜底（纯逻辑，可单测） |
| [asusfan/daemon.py](asusfan/daemon.py) | 常驻服务 + socket API |
| [asusfan/gui.py](asusfan/gui.py) | 图形窗口（原生 / 网页两套实现） |
| [asusfan/cli.py](asusfan/cli.py) | 命令行 |
| [systemd/](systemd/) | systemd 单元、桌面入口、模块加载配置 |
| [install.sh](install.sh) | 跨发行版安装脚本 |

---

## 3. 它能"自己找到办法"控制风扇

不同华硕机型的风扇可控性差别极大（ROG 有标准 pwm，消费级 Zenbook 往往什么都没有）。
`asusfan.hw` 按下面的顺序**自动探测**，第一个真正可写的胜出：

| 顺序 | 后端 | 适用机型 | 依赖 |
|---|---|---|---|
| 1 | `hwmon` | 暴露 `/sys/class/hwmon/*/pwm1` 的机型（多数 ROG/TUF、部分新机型） | 无（需权限） |
| 2 | `ec` | DSDT 里有 `FANL`/`GQFS` 的机型（本机 UM5302TA 走这条） | `modprobe ec_sys write_support=1` |
| 3 | `wmi` | `asus-wmi` 暴露 `DEVS/DSTS` 的机型（SPEC83 老接口） | debugfs |
| 4 | `acpi_call` | 上面都不行时，直接发 AML 调 ACPI 方法 | AUR `acpi_call-dkms` |
| 5 | `none` | 都不行 | 只读监视，**绝不写硬件** |

```bash
asusfan probe
```
会打印它试过哪些路、每条为什么失败。**换机器先跑这一条**。

### 本机（Zenbook UM5302TA）实测结论

* `asus_wmi` 的 `DEVS/DSTS` 在本机**全返回 `0xFFFFFFFE`**（BIOS 未实现），所以 `hwmon` 和 `wmi` 都不可用；
* 反编译 DSDT 找到真正的控制路径：

```asl
Scope (_SB.ATKD) {
    Method (FANL, 1) { ^^PCI0.SBRG.EC0.QFAN = Arg0; ECD2 (0x72, 0xB4) }
    Method (GQFS, 0) { Local0 = 0x00030000; Local0 |= (QFAN & 0x0F); }
}
```

* 于是 `ec` 后端复刻这条序列：写 `EC RAM[0x61]`，再按 `ECD2` 的时序（`EC66` 忙等待 → 写 `0x72` → 写 `0xB4`）通知 EC；
* EC 量程 `0..15`，对外统一换算成 `0..100%`。
* 其它机型可在 [asusfan/hw.py](asusfan/hw.py) 的 `EC_PROFILES` 里加一行；未收录的机型会尝试从 DSDT 自动解析 `FANL`，解析不到就明确报"不可写"，不会瞎写寄存器。

---

## 4. 图形界面

布局与 FS.ahk 一一对应：

* **顶部三张卡片**：CPU 温度 / 设定档位 / 实时转速
* **模式**：自动 / 手动
* **自动参数**：智能安静模式、安静倍速、快散倍速、升温窗口、快散时长、升温阈值、检测间隔、容差
* **温度安全兜底**：高温阈值 / 恢复阈值 / 兜底转速（滞回）
* **手动档位**：30% 45% 60% 80% 100%（点一下即时生效并写回配置）
* **温度曲线**：下限 / 上限 / 转速，最多 10 行，可增删
* **底部**：应用并保存 / 关闭

原生窗口需要 tkinter（`python-tk` / `python3-tk` / `python3-tkinter`）；
没有就用网页界面，功能完全一致，界面跑在 `http://127.0.0.1:8737/`。

命令行同样完整：

```bash
asusfan status              # 状态 JSON（温度/转速/档位/后端/曲线）
asusfan level 60            # 手动 60%
asusfan auto                # 切回自动温控
asusfan manual 80           # 手动 80%
asusfan restore             # 立即交还 BIOS/EC 自动控制
asusfan reload              # 重载 /etc/asusfan/config.ini
```

---

## 5. 控制逻辑（与 FS.ahk 逐条对齐）

每个轮询周期（默认 2000 ms）：

1. 读 CPU 温度（**只接受 `0 < v < 150`**，否则视为读不到 → 本轮不控制、不更新上次值）
2. 读当前风扇百分比（只用于显示）
3. 手动模式：**不下发**（风扇保持切换前的值，直到你点档位）
4. 自动模式：
   * **高温兜底**（仅"智能安静 + 兜底开关"时生效）：`≥ 高温阈值` 锁死兜底转速；`≤ 恢复阈值` 解除；
     兜底期间目标**不叠加任何倍率**，同时继续维护升温滑窗
   * **曲线查表**：半开区间 `[下限, 上限)`，按 `下限` 升序；**上限留空 = 该区间以上**；
     温度落在所有区间之外时取**最后一行**的转速（与 FS.ahk 一致）
   * **智能安静**：`安静 = max(round(曲线 × 安静倍速), 10)`；`快散 = min(round(曲线 × 快散倍速), 100)`
   * **快散触发**：`升温窗口` 秒内累计升温 `≥ 升温阈值`，则进入 `快散时长` 秒；新触发只**延长**不缩短，触发后清空滑窗
5. **容差**：只有 `上次值 = -1` 或 `|目标 − 上次| > 容差` 才真正写硬件

配置 `[General]` + `[Curve]` 沿用 Windows 侧的键名（`AutoMode` / `QuietFactor` / `Low1/High1/Speed1`…），
可以直接把 Windows 的 `config.ini` 内容抄过来用。

### 与 FS.ahk 的两处刻意差异

| 项 | FS.ahk | 本项目 | 原因 |
|---|---|---|---|
| 快散倍率缺省下限 | 无下限，可能压到 0% | 同样无下限，但结果夹在 `0..100` | 逻辑等价；你的配置 `FastFactor=0.85 < 1` 时"快散"会**降速**，这是原设计行为，未擅自"修正" |
| 参数读取 | 加载时不钳制（手改 INI 可越界） | 加载时钳制到 UI 合法范围 | 越界值在 Windows 上也只会在下次保存时被纠正；这里提前纠正更安全 |

---

## 6. 跨发行版安装

```bash
sudo bash install.sh              # 自动识别 python3、systemd、图标目录
```

* 安装到 `/usr/local`（可用 `PREFIX=/opt/asusfan sudo -E bash install.sh` 改）
* 配置在 `/etc/asusfan/config.ini`，**已存在则不覆盖**
* 同时装好：`asusfan` / `asusfan-daemon` / `asusfan-gui` 三个命令、systemd 服务、桌面入口、图标
* 卸载：`sudo bash install.sh --uninstall`（保留配置）

发行版差异：

| 发行版 | 原生窗口所需包 | 备注 |
|---|---|---|
| Arch / Manjaro | `tk`（Arch 把 tkinter 拆到 tk 包） | `install.sh --tz` |
| Debian / Ubuntu | `python3-tk` | `install.sh --tz` |
| Fedora | `python3-tkinter` | `install.sh --tz` |
| 其它 | — | 直接用网页界面，零依赖 |

`ec` 后端要求内核有 `CONFIG_ACPI_EC_DEBUGFS`（Arch 官方内核有）。
systemd 单元里已经带了 `ExecStartPre=-/sbin/modprobe ec_sys write_support=1`。

---

## 7. 风险与回退

* **写值硬夹在 0..100**（EC 后端换算到它自己的量程），写入后立即**回读校验**，不一致就报错且不认为成功。
* **EC 路线是最"底层"的**：我们复刻的是 BIOS 自己的 `FANL` 序列，含 EC 忙等待；但没有厂商文档背书，
  所以 `ec` 后端只在 `OSDT(0xBD)==1`（BIOS 已完成初始化）时才启用，否则拒绝工作。
* **温度读不到**：不下发、不覆盖上次值，界面显示 `--`。
* **一键回退**：
  ```bash
  asusfan restore                 # 交还自动
  sudo systemctl stop asusfan     # 停服务（退出时自动交还）
  ```
* **权限**：守护进程确实是 root（要读写 EC / sysfs）。systemd 单元里做了
  `ProtectSystem=full` + `ReadWritePaths=/sys /run /etc/asusfan`、`NoNewPrivileges` 等收窄。
  不想要 root 守护进程的话，可以不装 systemd，改成需要控制时手动 `sudo asusfan-daemon`。
* 本项目**不修改 BIOS 设置**、不写 EC 的其它寄存器、不碰电源/充电相关寄存器。

---

## 8. 已验证 / 未验证

已做（自动化测试通过）：

* 引擎逻辑单测：曲线查表、容差比较、快散触发与延长、兜底滞回（86°C 触发 / 74°C 解除）
* 端到端（假后端 + 可注入温度源）：状态读取、手动 80%、切回自动、配置提交与持久化、
  78°C 触发兜底 100% → 55°C 解除、Web API
* 网页模板渲染、无守护进程时的提示页、安装脚本语法

**尚未在这台真机上验证**（需要 root，等待授权）：

* `ec` 后端实写（此前用手工脚本验证过 `QFAN=4` 可写、`EC62=0xb4`、EC 不覆盖，但**尚未**验证
  不同数值对应的实际转速，也没验证 `asusfan-daemon` 端到端控制）
* 原生 tkinter 窗口（本机未装 tk，`install.sh --tz` 后即可验证）

---

## 9. 接下来

```bash
sudo -v                                   # 授权一次
sudo modprobe ec_sys write_support=1
asusfan probe                             # 应显示 ec 后端可写
sudo asusfan-daemon &                     # 或 sudo systemctl enable --now asusfan
asusfan status                            # 看温度/转速/档位
asusfan-gui                               # 打开窗口
```
