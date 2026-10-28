# Windows 侧任务：找出风扇 PWM 对应的 EC 寄存器地址

> 接收方：运行在 Windows 上的 AI 助手（DSH）
> 发起方：同一台机器的 Linux 侧
> 交付物：一个 **EC 寄存器地址**（形如 `0x9C`），以及配套的验证数据

---

## 一、任务

**找出 `AsusWinIO64.dll` 的 `HealthyTable_SetFanPwmDuty(v)` 最终写进了 EC 的哪个地址（0x00-0xFF）。**

拿到这个地址后，Linux 侧就能用 `ec_sys` 直接写同一个寄存器，实现与 Windows 完全一致的风扇控制（自定义曲线、手动档位、智能安静、高温兜底 —— 这些逻辑在 Linux 侧已经写好并测试通过，只差这个地址）。

---

## 二、背景：已经确认的事实（不要重复验证）

### 2.1 `AsusFanControl.exe` 确实能真正控制转速

这是上一轮用数字测出来的，可重复：

| 操作 | 实测 RPM |
|---|---|
| `--set-fan-speeds=10` | 363 ~ 397 |
| `--set-fan-speeds=50` | 2264 ~ 2348 |
| `--set-fan-speeds=100` | 3494 ~ 3558 |
| `SetFanPwmDuty(0)`（testmode=0） | 3152 |
| `SetFanPwmDuty(120)`（testmode=1） | ≈2150 |
| `SetFanPwmDuty(20)`（testmode=1） | **0（完全停转）** |

### 2.2 控制路径不是 WMI，是 ATK 驱动 IOCTL

```
设备:  \\.\AsusSAIO
IOCTL: 0x80102070
读 EC: 输入 buf[0]=0xBB, buf[1]=1, buf[2]=EC地址, buf[10..12]=1
       输出 16 字节，EC 寄存器值在 offset 11
读转速: AsusFanControl.exe --get-fan-speed=0
```

### 2.3 关键机制：test mode 会反转语义

- `GetFanTestMode()` 返回 0/1
- **testmode=0** 时 `SetFanPwmDuty(20)` → RPM=1103（正常比例）
- **testmode=1** 时 `SetFanPwmDuty(20)` → RPM=0（语义反转）
- 所以可用的控制路径是：`InitializeWinIo()` → `SetFanIndex(0)` → **保持 testmode=0** → `SetFanPwmDuty(v)`，`v ∈ 0..255`

### 2.4 EC 读取会阻塞（上一轮踩过的坑）

`IOCTL 0x80102070` 对部分地址会卡住不返回，导致整个 dump 超时失败。**必须**：
- 每次调用放在独立线程 + 2.5 秒超时
- 超时后重试一次，仍失败就标记 `None` 继续（不要中断整个 dump）
- 分批读取（0x00-0x3F / 0x40-0x7F / 0x80-0xBF / 0xC0-0xFF），每批之间 sleep 1 秒
- 地址间隔 sleep 0.12~0.15 秒

### 2.5 你上一轮的对比范围不够

你之前只对比了 EC 的 `0x10/0x11/0x40/0x48/0x4A/0x50-0x75`，**这些地址在 100% 与 10% 之间全部没有变化**。
→ 真正的寄存器不在这批白名单里，**必须做全表 0x00-0xFF 对比**。

---

## 三、执行

### 3.1 准备工作（很重要）

**先重启 Windows。重启后不要运行 FS.ahk、不要运行 AsusFanControlGUI。**

原因：现在机器的"自动模式"停在 3100 RPM 左右（偏高），说明上一轮的 test mode / 手动 PWM 没有干净退出，会污染基线数据。我们需要一个干净的起点。

### 3.2 运行现成脚本

我已经把脚本放在你机器上：`E:\AsusFanControl\find_pwm_reg.py`
（已实现 2.4 节全部超时保护，直接跑即可）

```powershell
# 用【管理员身份】打开 PowerShell
cd E:\AsusFanControl
python find_pwm_reg.py
```

它会自动完成：
1. 静默 60 秒，记录**真实自动模式基线** RPM
2. 在 `testmode=0` 下依次写 PWM = `0 / 60 / 120 / 180 / 255`
3. 每档稳定 12 秒后记录 RPM，并**全表 dump EC 0x00-0xFF**
4. 分析出"随 PWM 单调变化的 EC 地址"
5. 结果写入 `E:\AsusFanControl\ec_pwm_map.txt`

### 3.3 如果你想自己实现

核心循环：

```python
for v in (0, 60, 120, 180, 255):
    HealthyTable_SetFanTestMode(0)      # 确保非 test mode
    HealthyTable_SetFanIndex(0)
    HealthyTable_SetFanPwmDuty(v)
    time.sleep(12)                      # 等转速稳定
    rpm = AsusFanControl.exe --get-fan-speed=0
    table = {addr: read_ec(addr) for addr in range(0x100)}   # 全表，带超时
# 最后：对比 5 组 table，找只随 v 单调变化的地址
```

---

## 四、回传内容（必须包含）

请把 `ec_pwm_map.txt` 完整回传，其中**必须**有以下三部分：

### 4.1 每个 PWM 值对应的 RPM

```
v=0   -> ___ RPM
v=60  -> ___ RPM
v=120 -> ___ RPM
v=180 -> ___ RPM
v=255 -> ___ RPM
```

### 4.2 随 PWM 单调变化的 EC 地址列表

```
addr    v=0    v=60   v=120  v=180  v=255   单调
0x??    0x??   0x??   0x??   0x??   0x??    是
```

**如果没有任何地址变化**，也要明确说明，并附上失败/超时的地址列表。

### 4.3 顺带确认两件事（写进同一个文件）

**(A) WMI 通道是否真闭环**

用 PowerShell（SYSTEM 或管理员）调 `DEVS(Control_status=100, Device_ID=0x00110019)`：
- 记下返回值（之前看到的是 `0x64`，即参数回显）
- 调用后 **每 5 秒读一次 RPM，持续 30 秒**
- 再读 `DSTS(0x00110019)`，看它是否变化（之前看到 `0x30000` → `0x30004` → `0x3000F`）

**要回答**：WMI 通道是否能在 30 秒内改变 RPM？（还是只改变 DSTS 状态、不影响转速）

**(B) 真实自动模式基线**

**冷启动、不运行任何工具**时，自动模式的 RPM 是多少？

这个数据目前完全缺失 —— 所有历史数据里的"自动模式"其实都残留了上一轮的手动 PWM，导致基线不可信。

---

## 五、为什么这个地址如此关键

Linux 侧已经完成的验证：

| 测试 | 结果 |
|---|---|
| 以 root 调 `DEVS(0x00110019, 100)` | 返回 `0x64`（参数被 BIOS 接受） |
| 写入后读 EC RAM `0x61`（QFAN） | 值确实变成 `0x64` |
| **但风扇转速完全不变** | 用户听觉 + 温度斜率双重验证 |

而 Windows 侧 `SetFanPwmDuty` **能**改变转速。两者必然用了**不同的底层寄存器**。

Linux 上没有 `AsusWinIO64.dll`，也没有 `/dev/AsusSAIO`，唯一出路是**直接写 EC**。所以这个地址是打通 Linux 侧风扇控制的**最后一块拼图**。

---

## 六、附：Windows 侧的完整设备清单

```
E:\AsusFanControl\
  AsusFanControl.exe       8.7 KB   .NET 控制台，CLI 入口
  AsusFanControlGUI.exe   25.6 KB   .NET GUI
  AsusWinIO64.dll          1.07 MB  ★ 真正干活的库（原生 x64）
  PsExec.exe             716 KB     -s 以 SYSTEM 身份运行
  FS.ahk                  56 KB     AutoHotkey v2 调度器（1680 行）
  config.ini                        FS.ahk 配置
  win_fan_probe.py                  （上一轮）DLL 直接调用探针
  find_pwm_reg.py                   ★ 本任务要跑的脚本
  ec_pwm_map.txt                    ★ 本任务的输出，回传这个

E:\华硕风扇-验证原始数据\           上一轮的原始数据
E:\图吧工具箱202305\tools\综合检测\RWEverything\    EC 查看工具（备用）
```

---

## 七、一句话总结

**跑 `E:\AsusFanControl\find_pwm_reg.py`（先重启 Windows，别开其它风扇工具），把 `ec_pwm_map.txt` 回传。**
核心就一个数字：**PWM 写的是 EC 的哪个地址（0x00-0xFF）**。
