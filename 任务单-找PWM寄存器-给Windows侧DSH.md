# 任务单 · 找出风扇 PWM 的 EC 寄存器地址（Windows 侧）

> 上一轮成果：已确认 `AsusFanControl.exe` 能真正控制转速（100%→3494 RPM，10%→375 RPM，PWM=0→0 RPM）。
> 现在只差**一块拼图**：`HealthyTable_SetFanPwmDuty(v)` 最终写进 EC 的**哪个地址**。
> 拿到地址后，Linux 侧就能用 `ec_sys` 直接写同一个寄存器，实现完整的自定义转速控制。

---

## 一、已知情报（不要重复验证，直接用）

### 1.1 EC 读写协议（已验证可用）

你的 `ec_key.py` 里的方法是对的：

```python
DEV   = "\\\\.\\AsusSAIO"
IOCTL = 0x80102070
# 输入 16 字节：buf[0]=0xBB, buf[1]=1, buf[2]=EC地址, buf[10..12]=1
# 输出 16 字节，EC 寄存器值在 offset 11
```

**注意**：这个 IOCTL 对某些地址会阻塞（你的脚本多次 `!! 超时`）。缓解办法见下面第三节。

### 1.2 Windows 侧的实测数字（已确认，作为对照基准）

| 操作 | RPM |
|---|---|
| 自动模式（PWM 未被覆盖，温度 44-47°C） | **3140-3160**（注意：这是上次实验遗留的手动 PWM，不是真自动） |
| `--set-fan-speeds=10` | 363-397 |
| `--set-fan-speeds=50` | 2264-2348 |
| `--set-fan-speeds=100` | 3494-3558 |
| `SetFanPwmDuty(0)`（testmode=0） | 3152 |
| `SetFanPwmDuty(120)`（testmode=1） | ≈2150 |
| `SetFanPwmDuty(20)`（testmode=1） | **0** |
| 退出 test mode 后 | 先 0，然后 EC 慢慢接管爬升 |

### 1.3 关键机制（你的 E 组实验结论）

- `GetFanTestMode()` 返回 0/1
- **testmode=1 时 `SetFanPwmDuty(v)` 语义反转**：写 0 或 20 都导致 RPM=0
- **testmode=0 时 `SetFanPwmDuty(20)` → RPM=1103**（正常比例关系）
- 所以「可用」的控制路径是：
  `InitializeWinIo()` → `SetFanIndex(0)` → **保持 testmode=0** → `SetFanPwmDuty(v)`，v ∈ 0..255

---

## 二、本任务要做的事（按优先级）

### 任务 A（最重要）：全表 EC 对比，定位 PWM 寄存器

目的：找出 `SetFanPwmDuty` 改变时，EC 里**哪个地址跟着变**。

**要求**：在 **testmode=0** 下做，且**只改 PWM 一个变量**。

采样点建议：`v = 0, 60, 120, 180, 255`（5 个点足够，每档稳定 10 秒再读）

对每个 v：
1. `SetFanIndex(0)`
2. 确保 testmode=0（若为 1，先 `SetFanTestMode(0)`）
3. `SetFanPwmDuty(v)`
4. 等 10 秒（让转速稳定）
5. 用 `AsusFanControl.exe --get-fan-speed=0` 记录 RPM
6. **全表读 0x00-0xFF**（256 个地址）

最后对比 5 组数据，列出**只随 v 单调变化**的地址。

**关键实现细节（解决超时问题）**：
- 每个地址之间 `sleep(0.15)`，EC 忙时要重试
- 单次 IOCTL 调用放在**独立线程**并设 2 秒超时；超时就跳过该地址并记录为 `None`（不要让它卡死整个 dump）
- 若某个地址**反复超时**，单独标记，最后用另一轮补测
- 建议分批：`0x00-0x3F`、`0x40-0x7F`、`0x80-0xBF`、`0xC0-0xFF`，每批之间 `sleep(1)`

**输出**：把结果写成文件（例如 `ec_pwm_map.txt`），格式：

```
RPM 对照: v=0 -> xxx RPM | v=60 -> xxx RPM | v=120 -> xxx | v=180 -> xxx | v=255 -> xxx

addr   v=0   v=60  v=120 v=180 v=255   判断
0x61   00    3C    ...                  <== 单调变化
...
```

### 任务 B：验证 DEVS 通道在 Windows 上是否真能闭环

你已经跑了 `wmi_run_log2.txt`，但 RPM 基本没变（3401-3411）。请做一个更明确的对照：

1. 用 **PowerShell（SYSTEM 或管理员）** 调 WMI，按**正确参数顺序**：
   `DEVS(Control_status=100, Device_ID=0x00110019)` → 返回 `0x64`
   然后**立刻**（1 秒内）+ 每 5 秒读 RPM，持续 30 秒
2. 再调 `DEVS(Control_status=0, ...)`，同样观察 30 秒
3. 同时读 `DSTS(0x00110019)`，看它的值是否跟着 DEVS 变（你之前看到 `0x30000 → 0x30004 → 0x3000F`）

目的：判断 WMI 通道是不是"只是登记状态"（DSTS 变）但**不影响转速**。这与 Linux 侧的观察一致，若确认，就能锁定"WMI 无效、必须 EC 直写"。

### 任务 C：确认恢复自动控制的正确方法

现在机器的自动模式 RPM 停在 3100+（偏高），说明之前的 test mode / 手动 PWM 没有干净退出。请验证并给出**唯一正确的恢复序列**：

候选序列（逐个试，每次试完观察 60 秒 RPM 是否回落到合理值）：
1. `SetFanTestMode(0)` 然后 `SetFanPwmDuty(0)`
2. `SetFanPwmDuty(0)` 然后 `SetFanTestMode(0)`
3. 只调 `AsusFanControl.exe --set-fan-speeds=0`（它输出 `Test mode turned off`）
4. 上述都不行时：重启 Windows 后不运行任何工具，记录**真正的自动模式 RPM**（这是基准！）

**这一步很重要** —— 请务必给出「冷启动后、未运行任何工具时」的 RPM 基准值。目前所有数据里，自动模式的真实基线是缺失的。

---

## 三、可直接复用的代码骨架

```python
import ctypes, time, threading

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.CreateFileW.restype = ctypes.c_void_p
k32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
k32.DeviceIoControl.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
                                ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
                                ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]

DEV, IOCTL = r"\\.\AsusSAIO", 0x80102070
GENERIC_READ, GENERIC_WRITE, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL = (
    0x80000000, 0x40000000, 3, 0x80)


def open_dev():
    h = k32.CreateFileW(DEV, GENERIC_READ | GENERIC_WRITE, 0, None,
                        OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, None)
    return None if h in (None, ctypes.c_void_p(-1).value) else h


def read_ec(h, addr, timeout=2.0):
    """带超时的 EC 读取，超时返回 None（不让单个地址卡死整个 dump）。"""
    result = {}

    def work():
        buf = (ctypes.c_ubyte * 16)()
        buf[0], buf[1], buf[2] = 0xBB, 1, addr & 0xFF
        buf[10] = buf[11] = buf[12] = 1
        out = (ctypes.c_ubyte * 16)()
        got = ctypes.c_uint32(0)
        ok = k32.DeviceIoControl(h, IOCTL, buf, 16, out, 16, ctypes.byref(got), None)
        result["v"] = bytes(out)[11] if ok else None
        result["raw"] = bytes(out).hex(" ")

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(timeout)
    return result.get("v")          # None = 超时或失败


def dump_all(h, tag=""):
    table = {}
    for batch in range(4):
        lo, hi = batch * 0x40, batch * 0x40 + 0x40
        for a in range(lo, hi):
            table[a] = read_ec(h, a)
            time.sleep(0.15)
        time.sleep(1)
    return table
```

---

## 四、回传格式

```markdown
## 任务 A：EC 全表 PWM 对比
RPM 对照: v=0 -> ___ | v=60 -> ___ | v=120 -> ___ | v=180 -> ___ | v=255 -> ___
随 v 变化的地址（表格）
结论：PWM 寄存器 = 0x__（范围 0x00..0xFF）

## 任务 B：WMI DEVS 是否闭环
DEVS(100) 后 RPM 变化：___
DSTS 变化：___
结论：WMI 能否真正改转速 = 是/否

## 任务 C：恢复自动控制
冷启动后未运行工具时 RPM = ___
正确恢复序列 = ___
```

---

## 五、为什么这件事值得做（给 Windows 侧 DSH 的背景）

Linux 侧已经做到：

- 用 root 调 `DEVS(0x00110019, N)`，BIOS **接受**参数（返回 `0x64` 回显），EC `0x61` 也收到了值
- **但转速完全不变**（用户听觉 + 温度斜率双验证）

而 Windows 侧你刚刚证明 `SetFanPwmDuty` **能**改转速。两者必然用了**不同的底层路径**。既然 Linux 上没有 `AsusWinIO64.dll` / `AsusSAIO.sys`，唯一出路是**直接写 EC**。

所以：**只要拿到那个 EC 地址，Linux 侧立刻就能实现和 Windows 一样的完整转速控制（含曲线、手动档位、兜底）。**
