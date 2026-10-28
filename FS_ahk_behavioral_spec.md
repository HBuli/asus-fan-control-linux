# FS.ahk (AutoHotkey v2, 1680 lines) — Exact Behavioral Specification

Source analysed: `/mnt/win6/AsusFanControl/FS.ahk` (UTF-8, CRLF) and `/mnt/win6/AsusFanControl/config.ini` (UTF-16LE + BOM).

Scope note: everything below is derived from the complete file (all 1680 lines read). Line numbers refer to FS.ahk. All UI strings are quoted verbatim (Chinese).

---

## 0. Global constants, globals, and startup sequence (context needed by every other section)

### 0.1 Hard-coded paths / identifiers (lines 13–22)
| Name | Value |
|---|---|
| `VERSION` | `"2.0.0"` |
| `BASE` | `"E:\AsusFanControl"` |
| `FAN_EXE` | `"E:\AsusFanControl\AsusFanControl.exe"` |
| `PSEXEC` | `"E:\AsusFanControl\PsExec.exe"` |
| `CONFIG` | `"E:\AsusFanControl\config.ini"` |
| `TASK_NAME` | `"AsusFanSet"` |
| `ICON_PATH` | `"E:\AsusFanControl\icons\fS.ico"` |
| `SPEED_LEVELS` | `[30, 45, 60, 80, 100]` — the only manual speeds that exist |

### 0.2 Default / limit constants (lines 37–61)
| Name | Value | Meaning |
|---|---|---|
| `DEF_QUIET_FACTOR` | `0.50` | default `QuietFactor` |
| `DEF_FAST_FACTOR` | `1.20` | default `FastFactor` |
| `DEF_FAST_DURATION` | `120` | default `FastDuration` (seconds) |
| `DEF_RISE_THRESH` | `3` | default `RiseThreshold` (°C) |
| `DEF_RISE_WINDOW` | `180` | default `RiseWindow` (seconds) |
| `MIN_QUIET_SPD` | `10` | hard floor for the quiet-mode target (%) |
| `DEF_SYM_COUNT` | `12` | default `SymCount` |
| `DEF_SAFE_ENABLED` | `0` | default `SafeGuardEnabled` |
| `DEF_SAFE_HIGH` | `85` | default `SafeGuardHigh` (°C) |
| `DEF_SAFE_LOW` | `75` | default `SafeGuardLow` (°C) |
| `DEF_SAFE_SPEED` | `100` | default `SafeGuardSpeed` (%) |
| `QUIET_FACTOR_MIN/MAX` | `0.05` / `1.00` | clamp in ApplyConfig |
| `FAST_FACTOR_MIN/MAX` | `0.05` / `5.00` | clamp in ApplyConfig |
| `WIN_W` | `820` | window width |
| `WIN_H_BASE` | `440` | window height for 5 curve rows |
| `ROW_H` | `26` | curve row height |
| `ROW_MAX` | `10` | max curve rows |
| `CURVE_X` | `420` | curve column x |
| `CURVE_Y_START` | `248` | first curve row y |
| `BTN_Y` | `400` | button row y |

Colours (lines 24–35): `C_KEY="010203"` (window background AND transparent colour key), `C_CARD="1A2432"`, `C_TEXT="FFFFFF"`, `C_SUB="E0E8F0"`, `C_LINE="5A6A7C"`, `C_TEMP="A8C0D8"`, `C_MODE="C9B8D8"`, `C_RPM="B8D8C8"`, `C_WARN="E8A87C"` (**declared but never used anywhere**). `CARD_BGR := 0x0032241A`, `TEXT_BGR := 0x00FFFFFF`.

### 0.3 Runtime globals (lines 63–99) and their initial values
```
g_AutoMode = 0            g_SmartQuiet = 0
g_QuietFactor = 0.50      g_FastFactor = 1.20   g_FastDuration = 120
g_RiseThreshold = 3       g_RiseWindow = 180    g_SymCount = 12   g_SymEnabled = 1
g_SafeGuardEnabled = 0    g_SafeGuardHigh = 85  g_SafeGuardLow = 75
g_SafeGuardSpeed = 100    g_SafeGuardActive = 0
g_CheckInterval = 5000    g_Tolerance = 3       g_ManualSpeed = 45
g_Curve = []              g_LastCpuTemp = -1    g_LastApplied = -1  g_FanPct = -1
g_Polling = false         g_FastCoolUntil = 0   g_TempHistory = []
g_CurveRows = 5           g_RowData = []
```
(`g_FanPct`, `g_LastCpuTemp`, `g_LastApplied` use `-1` as the sentinel "no value yet". `g_FanPct` is a **percentage**, not RPM — see §4.5.)

### 0.4 Auto-execute startup order (lines 101–129) — exact
1. DPI awareness (best-effort: `SetProcessDpiAwarenessContext(-4)` then fallback `SetProcessDPIAware()`).
2. `if !A_IsAdmin` → `Run('*RunAs "' A_ScriptFullPath '"')` then `ExitApp` (self-elevate, UAC).
3. `if !FileExist(FAN_EXE)` → `MsgBox "找不到 AsusFanControl.exe`n" FAN_EXE, "错误", "Iconx"` then `ExitApp`.
4. `OnMessage(0x0133, OnEditColor)` (WM_CTLCOLOREDIT).
5. `EnsureConfig()` → `LoadConfig()` → `EnsureTask()` → `InitTray()`.
6. `OnMessage(0x0084, OnNCHitTest)` (WM_NCHITTEST).
7. Hotkeys registered: `^+Up::SpeedUp()` and `^+Down::SpeedDown()` (**Ctrl+Shift+Up / Ctrl+Shift+Down**).
8. `if !(g_AutoMode) { SetFan(g_ManualSpeed, true) }` — manual mode applies the stored manual speed immediately at launch.
9. `SetTimer PollTemp, g_CheckInterval` (initial period comes from the config, **not clamped at load time**; only ApplyConfig clamps it to ≥1000).
10. `PollTemp()` is called once immediately (so the first sample happens at t=0, then every `g_CheckInterval` ms).
11. The GUI is **not** built at startup; it is created lazily by the tray menu / `ShowConfigWindow()`.

---

## 1. CONFIG format: `EnsureConfig()`, `LoadConfig()`, `SortCurve()`

### 1.1 File format
* Single INI file `E:\AsusFanControl\config.ini`, exactly two sections: `[General]` and `[Curve]`.
* Written by AHK v2 `IniWrite` ⇒ **UTF-16LE with BOM, CRLF** (as observed on disk). Key order inside a section is not significant.
* `IniRead` is called with an explicit default for every key, so a missing key never aborts; `ToInt(raw, def)` / `ToNum(raw, def)` (lines 401–423) return the default when the raw string is empty or not numeric (`IsNumber`), otherwise `Round(Float(raw))` / `Float(raw)`.
* `Fix2(v)` (lines 425–439) formats a number as a fixed 2-decimal string: `n := Round(v*100)`, then `i := n // 100`, `f := Mod(n,100)`, `f` zero-padded to 2 digits ⇒ e.g. `0.6 → "0.60"`, `1.2 → "1.20"`, `0.05 → "0.05"`.

### 1.2 `EnsureConfig()` (lines 455–492) — runs only if the INI does **not** exist
If `FileExist(CONFIG)` → return immediately (it never repairs missing keys in an existing file). Otherwise it writes exactly:

| Section | Key | Written value |
|---|---|---|
| General | `AutoMode` | `1` |
| General | `SmartQuiet` | `0` |
| General | `QuietFactor` | `Fix2(0.50)` = `0.50` |
| General | `FastFactor` | `Fix2(1.20)` = `1.20` |
| General | `FastDuration` | `120` |
| General | `RiseThreshold` | `3` |
| General | `RiseWindow` | `180` |
| General | `SymCount` | `12` |
| General | `SymEnabled` | `1` |
| General | `SafeGuardEnabled` | `0` |
| General | `SafeGuardHigh` | `85` |
| General | `SafeGuardLow` | `75` |
| General | `SafeGuardSpeed` | `100` |
| General | `CheckInterval` | `5000` |
| General | `TempTolerance` | `3` |
| General | `ManualSpeed` | `45` |
| Curve | `Count` | `5` (`defaults.Length`) |
| Curve | `Low1=0  High1=30  Speed1=30` | |
| Curve | `Low2=30 High2=45 Speed2=45` | |
| Curve | `Low3=45 High3=60 Speed3=60` | |
| Curve | `Low4=60 High4=80 Speed4=80` | |
| Curve | `Low5=80 High5=""  Speed5=100` | `High5` is written **empty** |

Note the asymmetry: `EnsureConfig` writes `SmartQuiet=0`, `SafeGuardEnabled=0`, `FastFactor=1.20`, whereas the shipped/used `config.ini` has `SmartQuiet=1`, `SafeGuardEnabled=1`, `FastFactor=0.85` (see §1.6).

### 1.3 `LoadConfig()` (lines 494–565) — key-by-key read, fallback defaults
Per-key (`IniRead(section,key,default)` → conversion → global). Defaults shown are the *LoadConfig* defaults, which for `AutoMode` differ from `EnsureConfig`:

| Key (General) | IniRead default | Conversion | Global | LoadConfig fallback value |
|---|---|---|---|---|
| `AutoMode` | `"0"` | `ToInt(...,0)` | `g_AutoMode` | 0 |
| `SmartQuiet` | `"0"` | `ToInt(...,0)` | `g_SmartQuiet` | 0 |
| `CheckInterval` | `"5000"` | `ToInt(...,5000)` | `g_CheckInterval` | 5000 (no clamp) |
| `TempTolerance` | `"3"` | `ToInt(...,3)` | `g_Tolerance` | 3 (no clamp) |
| `ManualSpeed` | `"45"` | `ToInt(...,45)` | `g_ManualSpeed` | 45 (no clamp) |
| `SymCount` | `"12"` | `ToInt(...,12)` | `g_SymCount` | 12 (clamped to 1..40 only later, inside the overlay) |
| `SymEnabled` | `"1"` | `ToInt(...,1)` | `g_SymEnabled` | 1 |
| `QuietFactor` | `""` | `ToNum(...,0.50)` | `g_QuietFactor` | 0.50 (no clamp) |
| `FastFactor` | `""` | `ToNum(...,1.20)` | `g_FastFactor` | 1.20 (no clamp) |
| `FastDuration` | `""` | `ToInt(...,120)` | `g_FastDuration` | 120 (no clamp) |
| `RiseThreshold` | `""` | `ToInt(...,3)` | `g_RiseThreshold` | 3 (no clamp) |
| `RiseWindow` | `""` | `ToInt(...,180)` | `g_RiseWindow` | 180 (no clamp) |
| `SafeGuardEnabled` | `"0"` | `ToInt(...,0)` | `g_SafeGuardEnabled` | 0 |
| `SafeGuardHigh` | `"85"` | `ToInt(...,85)` | `g_SafeGuardHigh` | 85 |
| `SafeGuardLow` | `"75"` | `ToInt(...,75)` | `g_SafeGuardLow` | 75 |
| `SafeGuardSpeed` | `"100"` | `ToInt(...,100)` | `g_SafeGuardSpeed` | 100 |

**No numeric clamps at all happen on load** (unlike ApplyConfig, §6.9). A hand-edited `QuietFactor=99` or `CheckInterval=1` is honoured.

### 1.4 Curve reading (lines 522–545)
```
count := ToInt(IniRead(CONFIG,"Curve","Count","0"), 0)
g_Curve := []
Loop count {                                  ; A_Index = 1..count
    lo := IniRead(CONFIG,"Curve","Low"  A_Index, "")
    hi := IniRead(CONFIG,"Curve","High" A_Index, "")
    sp := IniRead(CONFIG,"Curve","Speed" A_Index,"")
    if (lo = "" || sp = "") { continue }      ; both Low and Speed are mandatory
    loI := ToInt(lo,-1);  spI := ToInt(sp,-1)
    if (loI < 0 || spI < 0) { continue }      ; non-numeric -> -1 -> dropped; also rejects negatives
    hiI := ""
    if (Trim(hi) != "") {
        hiI := ToInt(hi,-1)
        if (hiI < 0) { continue }             ; non-numeric High drops the whole row
    }
    g_Curve.Push({low: loI, high: hiI, speed: spI})   ; high is "" (unbounded) or an integer
}
```
Validation performed at load is **only**: `Low ≥ 0`, `Speed ≥ 0`, `High` absent-or-≥0. There is **no** check that `High > Low`, no `Low ≤ 150`, no `Speed ≤ 100`, no monotonicity check, and no per-row error message — invalid rows are silently skipped.

**Row count / Count handling**
* `Loop count` iterates exactly `Count` rows (keys `Low1..LowN`). `Count` itself is not clamped on read: a `Count=99` with keys present loads up to 99 rows into `g_Curve` (GetCurveSpeed then uses **all** of them, but the GUI only ever shows/writes the first `ROW_MAX = 10`, see §6).
* `Count` may be larger than the number of valid rows: invalid rows are skipped and are **not** renumbered on load.
* `Count = 0` (or all rows invalid) ⇒ built-in fallback curve (lines 547–554), pushing exactly:
  `{0,30,30}`, `{30,45,45}`, `{45,60,60}`, `{60,80,80}`, `{80,"",100}` (last row `high` is the empty string).
* `SortCurve()` is then called, and finally
```
g_CurveRows := g_Curve.Length
if (g_CurveRows < 1)  g_CurveRows := 1
if (g_CurveRows > ROW_MAX) g_CurveRows := ROW_MAX     ; ROW_MAX = 10
```
  Important: the **length of `g_Curve` is not clamped** — only the UI row counter `g_CurveRows` is clamped to 1..10.

### 1.5 `SortCurve()` (lines 567–586)
Plain **bubble sort, ascending by `.low`, stable w.r.t. `low` equality** (swap only when `g_Curve[j].low > g_Curve[j+1].low`). `n < 2` → return unchanged. Complexity irrelevant. `high`/`speed` are carried with their row. After sorting, index order is "coldest bucket first".

### 1.6 Actual on-disk `config.ini` (decoded, verbatim values)
```
[General]
AutoMode=1
CheckInterval=2000
TempTolerance=3
ManualSpeed=45
SmartQuiet=1
QuietFactor=0.60
FastFactor=0.85
FastDuration=60
RiseThreshold=3
RiseWindow=1000
SymEnabled=1
SymCount=12
SafeGuardEnabled=1
SafeGuardHigh=70
SafeGuardLow=60
SafeGuardSpeed=70
[Curve]
Count=9
Low1=0   High1=35  Speed1=30
Low2=40  High2=45  Speed2=35
Low3=45  High3=50  Speed3=40
Low4=50  High4=53  Speed4=50
Low5=53  High5=55  Speed5=55
Low6=55  High6=60  Speed6=60
Low7=60  High7=65  Speed7=65
Low8=65  High8=70  Speed8=70
Low9=70  High9=80  Speed9=80
```
Two real-data consequences worth preserving in the port:
* `RiseWindow=1000` is interpreted as **1000 seconds = 1 000 000 ms** (≈16.7 min) because of the `*1000` conversion, and `FastDuration=60` → 60 s.
* `FastFactor=0.85` is **below 1.0**, so the "fast cooling" branch actually *reduces* the curve speed for this config (`Round(base*0.85)`), and because it is not floored by `MIN_QUIET_SPD` it can go below 10 %.
* Curve rows 1 and 2 leave a gap: `[0,35)` and `[40,45)`; any temperature 35–39 falls through **every** row and therefore returns the **last** row's speed (80), see §3.

---

## 2. `PollTemp()` (lines 645–730) — the whole control loop

Registered with `SetTimer PollTemp, g_CheckInterval` (line 126 / 1666). Re-entrancy guarded by `g_Polling`.

### 2.1 Exact order of operations
```
1  if (g_Polling) { return }              ; re-entrancy guard
2  g_Polling := true
3  try {
4      temp := GetCpuTemp()                ; -1 on failure
5      if (temp != -1) { g_LastCpuTemp := temp }
6      pct := GetFanSpeed()                ; "" on failure
7      if (pct != "")  { g_FanPct := pct }
8      if (g_AutoMode && temp != -1) {
9          now := A_TickCount
10         ---- safety-guard hysteresis state machine ----
11         if (g_SmartQuiet && g_SafeGuardEnabled) {
12             if (!g_SafeGuardActive && temp >= g_SafeGuardHigh) {
13                 g_SafeGuardActive := 1
14                 TrayTip "风扇控制", "安全兜底触发：温度 " temp "°C ≥ " g_SafeGuardHigh "°C，强制风扇 " g_SafeGuardSpeed "%", 2
15             } else if (g_SafeGuardActive && temp <= g_SafeGuardLow) {
16                 g_SafeGuardActive := 0
17                 TrayTip "风扇控制", "温度回落至 " temp "°C ≤ " g_SafeGuardLow "°C，恢复智能安静", 2
18             }
19         } else {
20             g_SafeGuardActive := 0
21         }
22         ---- fast-rise / fast-cool window detection ----
23         if (g_SmartQuiet) {
24             window_ms := g_RiseWindow * 1000
25             while (g_TempHistory.Length > 0 && now - g_TempHistory[1].t > window_ms) {
26                 g_TempHistory.RemoveAt(1)          ; drop oldest
27             }
28             g_TempHistory.Push({t: now, v: temp})
29             minT := temp
30             for s in g_TempHistory { if (s.v < minT) { minT := s.v } }
31             diff := temp - minT
32             if (diff >= g_RiseThreshold) {
33                 newUntil := now + g_FastDuration * 1000
34                 if (newUntil > g_FastCoolUntil) { g_FastCoolUntil := newUntil }   ; extend only, never shorten
35                 g_TempHistory := [{t: now, v: temp}]                              ; reset history to this sample
36             }
37         } else {
38             g_TempHistory := []
39             g_FastCoolUntil := 0
40         }
41         ---- target speed ----
42         if (g_SmartQuiet && g_SafeGuardActive) {
43             target := g_SafeGuardSpeed                                   ; no multiplier applied at all
44         } else if (g_SmartQuiet) {
45             baseSpeed := GetCurveSpeed(temp)
46             if (now < g_FastCoolUntil) {
47                 target := Min(Round(baseSpeed * g_FastFactor), 100)       ; upper clamp only
48             } else {
49                 target := Max(Round(baseSpeed * g_QuietFactor), MIN_QUIET_SPD)   ; MIN_QUIET_SPD = 10
50             }
51         } else {
52             target := GetCurveSpeed(temp)
53         }
54         ---- write only if it moved more than the tolerance ----
55         if (g_LastApplied = -1 || Abs(target - g_LastApplied) > g_Tolerance) {
56             SetFan(target, true)                                          ; always silent=true
57         }
58     }
59     UpdateTrayTip()
60  }
61  g_Polling := false                      ; outside try; the try has no catch so errors are swallowed and this always runs
```

### 2.2 Active-mode selection
There is no explicit "mode" variable beyond `g_AutoMode`/`g_SmartQuiet`:
* `g_AutoMode = 0` ⇒ **manual**: no `SetFan` at all inside PollTemp (the fan keeps whatever was last written). Temperature and fan % are still sampled and the UI/tray still updates.
* `g_AutoMode = 1, g_SmartQuiet = 0` ⇒ **auto curve**: `target := GetCurveSpeed(temp)` verbatim, no factors, no floor, no guard (and `g_SafeGuardActive` is forced to 0 every poll).
* `g_AutoMode = 1, g_SmartQuiet = 1` ⇒ **smart quiet**: guard state machine + fast-rise detection + factor multiplication.

### 2.3 Fast-cool trigger (exact)
* History element: `{t: A_TickCount (ms), v: temp (°C)}`. `A_TickCount` wraps at 2^32 ms (~49.7 days); the code does no wrap handling.
* Window: `g_RiseWindow * 1000` ms. Pruning removes entries with `now - t > window_ms` (strictly greater → an entry exactly `window_ms` old is kept).
* The current sample is pushed **before** the comparison, so `minT` may equal `temp` (then `diff = 0`).
* Trigger: `diff >= g_RiseThreshold`, `diff = temp - min(history values)`.
* On trigger: `g_FastCoolUntil := Max(g_FastCoolUntil, now + g_FastDuration*1000)` (an already-running window is only ever extended), and the history is **replaced** by `[{t: now, v: temp}]`.
* Fast-cool is "active" while `now < g_FastCoolUntil` (`A_TickCount` comparison) — it is a deadline, not a counter.
* In non-smart-quiet auto mode (or manual), the state is cleared: `g_TempHistory := []`, `g_FastCoolUntil := 0`. Note that this clearing is inside `if (g_AutoMode && temp != -1)` — a failed temperature read or manual mode both leave `g_FastCoolUntil` frozen at its old value; only the smart-quiet=false path clears it, and only on a successful poll in auto mode.

### 2.4 Safety-guard hysteresis state machine (exact)
* Enabled only when `g_SmartQuiet && g_SafeGuardEnabled`; otherwise `g_SafeGuardActive := 0` **every** auto poll.
* Activate: `!g_SafeGuardActive && temp >= g_SafeGuardHigh` → `g_SafeGuardActive := 1` + TrayTip.
* Deactivate: `g_SafeGuardActive && temp <= g_SafeGuardLow` → `g_SafeGuardActive := 0` + TrayTip.
* While active, the target is exactly `g_SafeGuardSpeed` — **no** `QuietFactor`/`FastFactor` multiplication, **no** `MIN_QUIET_SPD` floor, **no** curve lookup. Fast-cool bookkeeping continues to run in parallel (comment: "兜底期间继续维护，方便退出后立即判断") so the fast-cool window can still be armed/extended while the guard is active.
* The flag is in-memory only (never persisted) and is explicitly reset by `SetAutoMode`, `ManualSet`, and by the UI radio path only indirectly (see §5).
* Guard thresholds are **not** re-validated at run time; only ApplyConfig guarantees `low ≤ high-2`.

### 2.5 Tolerance comparison
`if (g_LastApplied = -1 || Abs(target - g_LastApplied) > g_Tolerance) → SetFan(target, true)`.
* It compares the **target** against the **last commanded** value, not against the fan's reported value (`g_FanPct` is never used for control).
* Strict `>`: a change exactly equal to `g_Tolerance` is **not** written. `g_Tolerance = 0` ⇒ `Abs(target-last) > 0` ⇒ write on any difference.
* First ever write always happens (`g_LastApplied = -1`).
* `g_LastApplied` is only updated when `SetFan` does not throw (see §4.1), so a failed write is retried on the next poll.

### 2.6 Every variable PollTemp updates
| Variable | When |
|---|---|
| `g_Polling` | `true` at entry, `false` at the end (always) |
| `g_LastCpuTemp` | `temp != -1` |
| `g_FanPct` | `pct != ""` |
| `g_SafeGuardActive` | auto+smart+enabled: per hysteresis; any other auto poll: set to 0 |
| `g_TempHistory` | smart: pruned + push (+ reset on trigger); non-smart auto: `[]` |
| `g_FastCoolUntil` | smart: extended on trigger; non-smart auto: `0` |
| `g_LastApplied` | inside `SetFan` when the commands succeed |
| tray tooltip + the three UI cards | via `UpdateTrayTip()` → `UpdateCards()` (only if the GUI exists) |

Errors: `try` with **no `catch`** — any exception inside is silently swallowed, `g_Polling` is still reset, and the poll is simply skipped.

---

## 3. `GetCurveSpeed(temp)` (lines 790–804)

```
for p in g_Curve {                    ; g_Curve is sorted ascending by .low
    if (temp < p.low)  { continue }
    if (p.high = "" || temp < p.high) { return p.speed }
}
if (g_Curve.Length > 0) { return g_Curve[g_Curve.Length].speed }   ; last row after sorting
return 100
```
Exact semantics:
* Matching interval is **half-open `[low, high)`**: at `temp == low` the row matches; at `temp == high` it does **not** (the next row must claim it).
* `high = ""` means "this low and above" and always matches once `temp >= low`.
* Because rows are sorted by `low` ascending, the **first** matching row in index order wins. Overlapping rows therefore resolve to the lowest-`low` match.
* **Gap between rows** (e.g. `[0,35)` then `[40,45)`): no row matches, the loop falls through, and the function returns `g_Curve[last].speed` — the **highest-low** row's speed, i.e. the hottest bucket speed.
* **Below all rows** (e.g. `temp = -5` with lowest `low = 0`): `temp < 0` → every row `continue`s → returns the last row's speed (the *hottest* bucket). This is a genuine quirk — a sub-zero reading yields the maximum-curve speed.
* **Above all rows with a bounded last `high`**: falls through → returns the last row's speed (same result as intended).
* Empty curve: `100`.

---

## 4. External commands: `SetFan`, `RunAsSystem`, `GetCpuTemp`, `GetFanSpeed`, `EnsureTask`

### 4.1 `SetFan(speed, silent := false)` (lines 806–831)
```
speed := ToInt(speed, 0)      ; Round(Float(...)) -> integer, non-numeric => 0
if (speed < 0)   speed := 0
if (speed > 100) speed := 100
shell := ComObject("WScript.Shell")
try {
    cmd1 := 'schtasks /change /tn "AsusFanSet" /tr "E:\AsusFanControl\AsusFanControl.exe --set-fan-speeds=<speed>"'
    shell.Run(A_ComSpec ' /c ' cmd1, 0, true)                                    ; 0 = hidden, true = wait
    shell.Run(A_ComSpec ' /c schtasks /run /tn "AsusFanSet"', 0, true)
    g_LastApplied := speed
    if !silent { TrayTip "风扇控制", "已设置为 " speed "%", 1 }
} catch as e {
    if !silent { TrayTip "风扇控制", "设置失败: " e.Message, 1 }
}
UpdateCards()
```
* The CLI is `AsusFanControl.exe --set-fan-speeds=<N>` with `N` an integer 0..100.
* **The mechanism is schtasks, not PsExec**: it first rewrites the registered task's action via `schtasks /change`, then triggers it with `schtasks /run`. The task itself is registered with `/ru SYSTEM /rl HIGHEST`, so the write happens as SYSTEM. Both shell.Run calls are blocking and hidden.
* `A_ComSpec` is normally `C:\Windows\system32\cmd.exe`.
* `silent` only gates the two TrayTips. **All four call sites pass `true`** (lines 123, 724, 756, 1672) ⇒ both TrayTip branches are dead code in practice.
* No verification is done that the fan actually changed; `g_LastApplied` is set optimistically whenever the two `Run` calls do not throw.
* The catch swallows any COM/exec error (message shown only if `silent=false`, i.e. never).

### 4.2 `RunAsSystem(args)` (lines 833–859) — the read path uses PsExec
```
static seq := 0 ; seq++
tmpBat := A_Temp "\_fanctl_" seq ".bat"
tmpOut := A_Temp "\_fanctl_" seq ".txt"
try {
    if FileExist(tmpOut) FileDelete tmpOut
    bat := "@echo off`r`n"
         . '"E:\AsusFanControl\PsExec.exe" -accepteula -nobanner -s "E:\AsusFanControl\AsusFanControl.exe" <args> > "<tmpOut>" 2>&1' . "`r`n"
    if FileExist(tmpBat) FileDelete tmpBat
    FileAppend bat, tmpBat, "CP0"                    ; CP0 = system ANSI code page
    shell := ComObject("WScript.Shell")
    shell.Run('cmd.exe /c "' tmpBat '"', 0, true)    ; hidden, blocking
    out := FileExist(tmpOut) ? FileRead(tmpOut, "CP0") : ""
    try FileDelete tmpBat
    try FileDelete tmpOut
    return out
} catch {
    return ""
}
```
* PsExec flags, exact and in this order: `-accepteula -nobanner -s` (no `-d`, no `-i`, no `-h`; `-s` = run as SYSTEM).
* `args` is appended raw and **unquoted** after the exe path.
* Output + stderr are captured to a temp file, read back as ANSI (`CP0`), then both temp files are deleted. Temp names are `%TEMP%\_fanctl_<n>.bat|.txt` with a monotonically increasing static counter.
* **No retry, no timeout** (relies on cmd/Psexec terminating), and any failure returns `""`, which every caller treats as "no data".

### 4.3 `GetCpuTemp()` (lines 861–873)
```
out := RunAsSystem("--get-cpu-temp")
if (out = "") return -1
if RegExMatch(out, "(?i)current\s+cpu\s+temp[^0-9]*(\d+)", &m) {
    v := Integer(m[1])
    if (v > 0 && v < 150) return v
}
return -1
```
* Parsed from a line matching `current cpu temp` (case-insensitive, `\s+` between words) followed by any run of non-digits and then the first integer.
* Accepted range for a *valid* reading is strictly `0 < v < 150`; anything else (including 0 and ≥150) ⇒ `-1` = "unknown".
* `-1` propagates as "no update" (§2.1 step 5) and blocks all auto control for that cycle.

### 4.4 `GetFanSpeed()` (lines 875–890)
```
out := RunAsSystem("--get-fan-speeds")
if (out = "") return ""
1) RegExMatch(out, "(?i)fan\s*speeds?\s*[:=]?\s*(\d+)", &m) -> Integer(m[1])
2) RegExMatch(out, "(\d+)\s*%", &m)                         -> Integer(m[1])
3) RegExMatch(out, "^\s*(\d+)\s*$", &m)                     -> Integer(m[1])   ; whole output is just the number
otherwise return ""
```
* Returns an **integer percentage** (or `""`), never RPM. It takes only the first number of the first matching pattern; multi-fan output is not supported.
* The `--get-fan-speeds` flag name is plural; the regex accepts `fan speed` or `fan speeds` with an optional `:`/`=`.

### 4.5 `EnsureTask()` (lines 588–595)
```
shell := ComObject("WScript.Shell")
cmd := 'schtasks /create /tn "AsusFanSet" /tr "E:\AsusFanControl\AsusFanControl.exe --set-fan-speeds=45" /sc once /st 00:00 /ru SYSTEM /rl HIGHEST /f'
try shell.Run(A_ComSpec ' /c ' cmd, 0, true)
```
* Creates a one-shot task named `AsusFanSet` running as `SYSTEM` at run level `HIGHEST`, `/f` overwrites, scheduled `/sc once /st 00:00`; the scheduler is never used to trigger the task — only the action text matters, because `SetFan` rewrites it with `/change` and then forces a run.
* The initial `--set-fan-speeds=45` is a placeholder; the first real value comes from the first `SetFan` call (startup or first auto poll).
* No error handling/reporting at all (bare `try`), and no verification that the task was created.

---

## 5. `SetAutoMode`, `ManualSet`, `SpeedUp`, `SpeedDown`

### 5.1 `SetAutoMode(mode)` (lines 732–747)
```
g_AutoMode := mode ? 1 : 0
if (!g_AutoMode) g_SafeGuardActive := 0
try IniWrite g_AutoMode, CONFIG, "General", "AutoMode"
TrayTip "风扇控制", g_AutoMode ? "已切换到自动温控" : "已切换到手动模式", 1
if (g_AutoMode) PollTemp()                       ; immediate re-evaluation; may SetFan
UpdateTrayTip()
if IsObject(g_Ui) && g_Ui.HasProp("gui")  -> try OnModeSwitchUI(g_AutoMode, false)
```
* Called by the tray menu items `切换到自动温控` / `切换到手动模式` (values 1 / 0).
* **Switching to manual this way does not apply `g_ManualSpeed`** — the fan keeps the last auto target until the user picks a manual level (radio) or presses a hotkey. The UI radio path behaves identically (its `OnModeSwitchUI(false,true)` also never calls `SetFan`).
* Switching to auto polls immediately, so the curve is applied within the same call.

### 5.2 `ManualSet(speed)` (lines 749–764) — the only path that writes manual speed
```
g_ManualSpeed := speed
g_AutoMode := 0
g_SafeGuardActive := 0
try IniWrite speed, CONFIG, "General", "ManualSpeed"
try IniWrite 0,     CONFIG, "General", "AutoMode"
SetFan(speed, true)                              ; applied immediately, clamped 0..100 inside SetFan
UpdateTrayTip()
if g_Ui.manualRadios -> try SyncManualRadioUI()
if g_Ui.gui          -> try OnModeSwitchUI(false, false)
```
* `speed` is written to the INI **unclamped** (only `SetFan` clamps); in practice it is always one of `SPEED_LEVELS`.
* Entered from: the 5 manual-level radios (`30% 45% 60% 80% 100%`), and the two hotkeys via SpeedUp/SpeedDown.

### 5.3 `SpeedUp()` (lines 766–775)
* Scan `SPEED_LEVELS = [30,45,60,80,100]` in order; first `lv > g_ManualSpeed` → `ManualSet(lv)`.
* If none is greater (current ≥ 100) → `ManualSet(100)`.
* Examples: 30→45, 45→60, 80→100, 45.6→60, 100→100. A value not in the list (e.g. `ManualSpeed=50` from a hand-edited INI) still snaps up to the next listed level (60).

### 5.4 `SpeedDown()` (lines 777–788)
* Scan `SPEED_LEVELS` from the end; first `lv < g_ManualSpeed` → `ManualSet(lv)`.
* If none is smaller (current ≤ 30) → `ManualSet(30)`.

### 5.5 Hotkeys
* `^+Up` (Ctrl+Shift+Up) → `SpeedUp()`
* `^+Down` (Ctrl+Shift+Down) → `SpeedDown()`

### 5.6 Mode-switch side effects summary (`OnModeSwitchUI`, lines 1270–1295)
* Toggles visibility of `g_Ui.autoCtrls` (`isAuto`) vs `g_Ui.manualCtrls` (`!isAuto`).
* If `doPersist` (radio clicks): `g_AutoMode := isAuto?1:0`, `IniWrite AutoMode`, `if auto -> PollTemp()`, `UpdateTrayTip()`. **It does not clear `g_SafeGuardActive`** — unlike `SetAutoMode`/`ManualSet`. The flag therefore survives a UI switch to manual and back; it is only re-evaluated in the next auto poll (and would be re-armed/kept immediately if the temperature is still ≥ `SafeGuardHigh`).
* Repaint timers at −80 ms (glass) and −140 ms (overlay resize).

---

## 6. UI

### 6.1 Window (lines 964–977, 1233–1245)
* `Gui("-Resize -MaximizeBox -MinimizeBox -Caption +E0x00020000", "风扇控制 v2.0.0")` — **borderless** (`-Caption`), not resizable, not maximizable/minimizable. Title text is `风扇控制 v2.0.0` (title bar is invisible; the title is still the window title).
* Font `s9 "Microsoft YaHei UI"` by default (s8/s10/s11/s22 in places), `MarginX = MarginY = 0`, `BackColor = C_KEY = #010203`, and after `Show` it calls `WinSetTransColor C_KEY` → the `#010203` pixels become click-through/transparent (the "glass" look). `ApplyGlass()` adds DWM rounding (`DwmSetWindowAttribute` attr 33 = 2) and a `SetWindowCompositionAttribute` accent (state 4, flags 2, gradient colour `0x99281810`).
* Dragging: `OnNCHitTest` returns `2` (HTCAPTION) when the client-relative y is `0 ≤ y < 54`, else `1` (HTCLIENT) — i.e. only the top 54 px strip drags the window.
* Size: `W = WIN_W = 820`, `H = AutoWinH()`:
  `h := 440; if (g_CurveRows > 5) h := 440 + (g_CurveRows-5)*26; maxH := ScreenLogicH()-80; if (h > maxH) h := maxH`, where `ScreenLogicH() = A_ScreenHeight / (A_ScreenDPI/96.0)`.
* `Show("w820 h<H> NoActivate")`. There is **no OK button and no Cancel button** — only `应用并保存` and `关闭`.
* Created lazily; `ShowConfigWindow()` re-shows/activates the existing GUI if it exists (with −120/−200 ms repaint timers), otherwise calls `BuildConfigGui()`. `关闭`/`HideConfig()` calls `DestroySymbolOverlay()` then `Hide()` — the window object and all control values are kept, so hidden edits are preserved but **not saved**.
* A decorative GDI+ "falling symbols" layered overlay (`InitSymbolOverlay`/`RenderSymbolOverlay`, timer 30 ms, symbols from a 41-char list, count `Max(1, Min(40, g_SymCount))`) is drawn over the window. Purely cosmetic; Windows-only.

### 6.2 Every user-facing control, in creation order
Coordinates are AHK `x y w h` in logical px. `editOpts = " -E0x200 Background1A2432 cFFFFFF"` (`-E0x200` removes the edit's `WS_EX_CLIENTEDGE`, so the edit is flat on the card colour) and each edit has a 1-px `C_LINE` "underline" text drawn 19 px below it. `+0x1000` on the radio/checkbox controls is `BS_PUSHLIKE` (the control is drawn as a push button).

| # | Type | Text / label (verbatim) | Position | Variable / config key | Notes |
|---|---|---|---|---|---|
| 1 | Text (title, s11 Bold) | `风扇控制  v2.0.0` (two spaces) | x22 y16 w400 h26 | — | |
| 2 | Text (card 1 bg) | — | x15 y62 w260 h88 | — | background `C_CARD` |
| 3 | Text (s9, centered) | `CPU 温度` | x15 y74 w260 h18 | — | colour `C_SUB` |
| 4 | Text (s22 Bold, centered) | initial `--` | x15 y96 w260 h52 | `g_Ui.tempVal` | colour `C_TEMP` |
| 5 | Text (card 2 bg) | — | x280 y62 w260 h88 | — | |
| 6 | Text (s9, centered) | `设定档位` | x280 y74 w260 h18 | — | |
| 7 | Text (s22 Bold, centered) | initial `--` | x280 y96 w260 h52 | `g_Ui.modeVal` | colour `C_MODE` |
| 8 | Text (card 3 bg) | — | x545 y62 w260 h88 | — | |
| 9 | Text (s9, centered) | `实时转速` | x545 y74 w260 h18 | — | |
| 10 | Text (s22 Bold, centered) | initial `--` | x545 y96 w260 h52 | `g_Ui.rpmVal` | colour `C_RPM` |
| 11 | Text (s10) | `模式` | x20 y163 w50 h20 | — | |
| 12 | Radio | ` 自动 ` (leading+trailing space) | x72 y160 w80 h26 | `vModeAuto` → `AutoMode` | `+Group`; Click → `OnModeSwitchUI(true,true)` |
| 13 | Radio | ` 手动 ` (leading+trailing space) | x156 y160 w80 h26 | `vModeManual` → `AutoMode` | Click → `OnModeSwitchUI(false,true)` |
| 14 | Checkbox | `智能安静模式` | x20 y200 w200 h22 | `vSmartQuiet` → `SmartQuiet` | visible in auto mode only |
| 15 | Text | `安静倍速` | x20 y228 w55 h20 | — | auto only |
| 16 | Edit (centered) | value `Fix2(g_QuietFactor)` e.g. `0.60` | x78 y226 w50 h20 | `g_Ui.qEdit` → `QuietFactor` | auto only |
| 17 | Text | `×` | x130 y228 w15 h20 | — | `C_SUB`, auto only |
| 18 | Text | `快散倍速` | x155 y228 w60 h20 | — | auto only |
| 19 | Edit (centered) | `Fix2(g_FastFactor)` e.g. `0.85` | x218 y226 w50 h20 | `g_Ui.fEdit` → `FastFactor` | auto only |
| 20 | Text | `×` | x270 y228 w15 h20 | — | auto only |
| 21 | Text | `升温窗口` | x295 y228 w55 h20 | — | auto only |
| 22 | Edit (centered) | `String(g_RiseWindow)` e.g. `1000` | x353 y226 w50 h20 | `g_Ui.wEdit` → `RiseWindow` | unit label is 秒 (seconds) |
| 23 | Text | `秒` | x405 y228 w15 h20 | — | auto only |
| 24 | Text | `快散时长` | x20 y256 w55 h20 | — | auto only |
| 25 | Edit (centered) | `String(g_FastDuration)` | x78 y254 w50 h20 | `g_Ui.dEdit` → `FastDuration` | unit 秒 |
| 26 | Text | `秒` | x130 y256 w15 h20 | — | auto only |
| 27 | Text | `升温阈值` | x155 y256 w55 h20 | — | auto only |
| 28 | Edit (centered) | `String(g_RiseThreshold)` | x213 y254 w50 h20 | `g_Ui.rEdit` → `RiseThreshold` | unit °C |
| 29 | Text | `°C` | x265 y256 w20 h20 | — | auto only |
| 30 | Text | `符号数` | x20 y284 w55 h20 | — | auto only |
| 31 | Edit (centered) | `String(g_SymCount)` | x78 y282 w50 h20 | `g_Ui.sEdit` → `SymCount` | auto only |
| 32 | Checkbox | `启用符号飘落` | x140 y284 w220 h22 | `vSymEnabled` → `SymEnabled` | auto only |
| 33 | Text | `检测间隔` | x20 y312 w65 h20 | — | auto only |
| 34 | Edit (centered) | `String(g_CheckInterval)` | x88 y310 w55 h20 | `g_Ui.iEdit` → `CheckInterval` | unit ms |
| 35 | Text | `ms` | x148 y312 w24 h20 | — | auto only |
| 36 | Text | `容差` | x190 y312 w40 h20 | — | auto only |
| 37 | Edit (centered) | `String(g_Tolerance)` | x232 y310 w55 h20 | `g_Ui.tEdit` → `TempTolerance` | unit % |
| 38 | Text | `%` | x292 y312 w20 h20 | — | auto only |
| 39 | Checkbox | `温度安全兜底（仅智能安静模式下生效）` | x20 y340 w380 h22 | `vSafeGuard` → `SafeGuardEnabled` | auto only |
| 40 | Text | `高温` | x20 y368 w36 h20 | — | auto only |
| 41 | Edit (centered) | `String(g_SafeGuardHigh)` | x58 y366 w50 h20 | `g_Ui.sgHighEdit` → `SafeGuardHigh` | °C |
| 42 | Text | `°C` | x110 y368 w22 h20 | — | auto only |
| 43 | Text | `恢复` | x150 y368 w36 h20 | — | auto only |
| 44 | Edit (centered) | `String(g_SafeGuardLow)` | x188 y366 w50 h20 | `g_Ui.sgLowEdit` → `SafeGuardLow` | °C |
| 45 | Text | `°C` | x240 y368 w22 h20 | — | auto only |
| 46 | Text | `转速` | x280 y368 w36 h20 | — | auto only |
| 47 | Edit (centered) | `String(g_SafeGuardSpeed)` | x318 y366 w50 h20 | `g_Ui.sgSpdEdit` → `SafeGuardSpeed` | % |
| 48 | Text | `%` | x370 y368 w18 h20 | — | auto only |
| 49 | Text (`C_SUB`) | `手动档位（点击即时生效）` | x20 y200 w380 h20 | — | manual only |
| 50–54 | 5 × Radio | `30%`, `45%`, `60%`, `80%`, `100%` | x = 20/96/172/248/324, y230, w70 h40 | `g_Ui.manualRadios[]`; value written to `ManualSpeed` | first has `+Group`; Click → `ManualLevelClick(lv)` → `ManualSet(lv)` |
| 55 | Text (`C_SUB`) | `当前档位会写入配置文件，重启后保持` | x20 y290 w380 h20 | — | manual only |
| 56 | Text | `检测间隔` | x20 y326 w65 h20 | — | manual only |
| 57 | Edit (centered) | `String(g_CheckInterval)` | x88 y324 w55 h20 | `g_Ui.mIEdit` → `CheckInterval` | manual-only **duplicate** of control #34 |
| 58 | Text | `ms` | x148 y326 w24 h20 | — | manual only |
| 59 | Text | `容差` | x190 y326 w40 h20 | — | manual only |
| 60 | Edit (centered) | `String(g_Tolerance)` | x232 y324 w55 h20 | `g_Ui.mTEdit` → `TempTolerance` | manual-only **duplicate** of #37 |
| 61 | Text | `%` | x292 y326 w20 h20 | — | manual only |
| 62 | Button | `应用并保存` | x20 y400 w170 h34 | `g_Ui.btnSave` | Click → `ApplyConfig()` |
| 63 | Button | `关闭` | x200 y400 w170 h34 | `g_Ui.btnClose` | Click → `HideConfig()` (hide only, **no save, no revert**) |
| 64 | Text | `温度曲线` | x420 y200 w200 h20 | — | right column |
| 65 | Button | `+ 添加档位` | x690 y198 w110 h22 | `g_Ui.btnAddRow` | Click → `AddCurveRow()` |
| 66 | Text (s8 centered) | `下限 °C` | x440 y225 w90 h16 | — | column header |
| 67 | Text (s8 centered) | `上限 °C` | x540 y225 w90 h16 | — | column header |
| 68 | Text (s8 centered) | `转速 %` | x640 y225 w90 h16 | — | column header |
| 69–139 | 10 × row = Edit+Edit+Edit+3×underline+Button | edits empty; button `×` | low x440, high x540, speed x640, all w90 h20, y = 248+(i-1)*26; underlines at y+21 w90 h1; `×` at x740 y y w26 h20 | `g_Ui.rowData[i] = {low,high,speed,ln1,ln2,ln3,del,y}` → `Curve LowN/HighN/SpeedN` | row i is **visible iff `i <= visRows`**; `del` Click → `DeleteCurveRow(i)` (index bound at build time) |
| 140 | Text (s8) | `上限留空 = 该区间以上（仅最后一行可留空）` | x420, y = 248 + visRows*26 + 4, w400 h16 | `g_Ui.tHint` | moved on add/delete |

**There is no slider control anywhere.** The "manual level selector" is exactly the five radios #50–54. There is no RPM read-out (the third card shows the fan *percentage* returned by `--get-fan-speeds`).

### 6.3 Curve row visibility maths
* `visRows := MaxVisibleRows(H)` where `MaxVisibleRows(H) { avail := H - 248 - 30; n := Floor(avail/26); if (n<3) n:=3; if (n>10) n:=10; return n }`, then `if (visRows > g_CurveRows) visRows := g_CurveRows`.
* Values filled from `g_Curve`: `low := String(p.low)`, `high := (p.high = "") ? "" : String(p.high)`, `speed := String(p.speed)`, for the first `ROW_MAX = 10` rows only (`if (i > ROW_MAX) break`).
* Rows with index > `g_CurveRows` exist as controls but are hidden and empty.

### 6.4 Initial control state (lines 1217–1226)
`rbAuto.Value := 1` if `g_AutoMode` else `rbManual.Value := 1`; `cbQuiet.Value := g_SmartQuiet`; `cbSym.Value := g_SymEnabled`; `cbSafe.Value := g_SafeGuardEnabled`; then `SyncManualRadioUI()`.
`SyncManualRadioUI()` (1248–1264) selects the manual radio whose `SPEED_LEVELS` value has the smallest `Abs(lv - g_ManualSpeed)` (**first/lowest wins ties**).

### 6.5 `AddCurveRow()` (lines 1297–1337)
1. `if (g_CurveRows >= ROW_MAX)` → `TrayTip "风扇控制", "已达最大档位数 10", 1` and return.
2. `newRows := g_CurveRows + 1`; `newH := 440`, `if (newRows > 5) newH := 440 + (newRows-5)*26`.
3. `maxH := ScreenLogicH() - 80`; `if (newH > maxH)` → `TrayTip "风扇控制", "屏幕空间不足，无法添加更多档位", 1` and return.
4. `g_CurveRows := newRows`; make all 7 controls of that row visible; move the hint to `y = 248 + g_CurveRows*26 + 4`; `gui.Move(gx, gy, W, newH)`; repaint timers.
5. The new row is empty and is **not** added to `g_Curve` — it only becomes a curve entry when `应用并保存` is pressed with valid values.

### 6.6 `DeleteCurveRow(idx, *)` (lines 1339–1386)
1. `if (g_CurveRows <= 1) return` (silent, minimum 1 row).
2. `if (idx < 1 || idx > g_CurveRows) return`.
3. Shift the *values* of rows `idx+1..g_CurveRows` up one position (`j-1 := j.value` for low/high/speed), then clear the now-unused last row's values and hide its 7 controls.
4. `g_CurveRows--`; move hint to `248 + g_CurveRows*26 + 4`; `newH := 440 (+ (rows-5)*26 if rows > 5)`; `gui.Move(...)`; repaint timers.
5. No confirmation dialog. Deleting a row does not modify `g_Curve` until Apply.

### 6.7 `ApplyConfig()` (lines 1466–1680) — validation, clamps, persistence
Source edits: `iVal := g_AutoMode ? g_Ui.iEdit.Value : g_Ui.mIEdit.Value` and `tVal := g_AutoMode ? g_Ui.tEdit.Value : g_Ui.mTEdit.Value` (the two duplicate interval/tolerance edits; **the one belonging to the currently hidden mode is ignored**).

Clamps / defaults (default supplied to the converter is used when the field is empty or non-numeric):
| Field | Convert | Clamp |
|---|---|---|
| interval | `ToInt(..,5000)` | `if < 1000 → 1000` (**no upper bound**) |
| tolerance | `ToInt(..,3)` | `if < 0 → 0` (**no upper bound**) |
| QuietFactor | `ToNum(..,0.5)` | `[0.05, 1.00]`, then `Round(qf,2)` |
| FastFactor | `ToNum(..,1.2)` | `[0.05, 5.00]`, then `Round(ff,2)` |
| FastDuration | `ToInt(..,120)` | `[10, 1800]` |
| RiseThreshold | `ToInt(..,3)` | `[1, 30]` |
| RiseWindow | `ToInt(..,180)` | `[10, 1800]` |
| SymCount | `ToInt(..,12)` | `[1, 40]` |
| SafeGuardEnabled | checkbox | `1`/`0` |
| SafeGuardHigh | `ToInt(..,85)` | `[40, 120]` |
| SafeGuardLow | `ToInt(..,75)` | `if < 30 → 30`; then `if (sgl >= sgh - 1) sgl := sgh - 2; if (sgl < 30) sgl := 30` (guarantees ≥2 °C of hysteresis; max reachable value 118 when `sgh = 120`) |
| SafeGuardSpeed | `ToInt(..,100)` | `[0, 100]` |

Curve validation per visible row (`Loop g_CurveRows`, values `Trim`med):
* skip (silently) if `low = ""` or `speed = ""`;
* `loI := ToInt(lo,-999)`, `spI := ToInt(sp,-999)`; skip if either equals `-999` (that is the "not a number" marker; note `ToInt` rounds, so a literal `-999` is also rejected);
* `hiI := ""` when `high = ""`, else `ToInt(hi,-999)` and skip the row if `-999`;
* skip if `loI < 0 || loI > 150 || spI < 0 || spI > 100`;
* skip if `hiI != "" && (hiI <= loI || hiI > 150)` — i.e. the upper bound must be strictly greater than the lower bound and ≤150.
* If **no** row survives: `MsgBox "曲线至少需要一个有效区间", "错误", "Iconx"` and **return without saving anything** (state, INI and timers are untouched).
* Surviving rows are bubble-sorted ascending by `low` with the same algorithm as `SortCurve()`.

Then, in order: assign `g_CheckInterval`, `g_Tolerance`, `g_Curve`, `g_AutoMode := g_Ui.gui["ModeAuto"].Value ? 1 : 0`, `g_SmartQuiet`, `g_SymEnabled`, `g_QuietFactor`, `g_FastFactor`, `g_FastDuration`, `g_RiseThreshold`, `g_RiseWindow`, `g_SymCount`, `g_SafeGuardEnabled`, `g_SafeGuardHigh`, `g_SafeGuardLow`, `g_SafeGuardSpeed`.
* It does **not** touch `g_ManualSpeed` and does **not** recompute `g_CurveRows`.
* INI writes (exact key set, all `[General]`): `AutoMode, SmartQuiet, SymEnabled, QuietFactor(Fix2), FastFactor(Fix2), FastDuration, RiseThreshold, RiseWindow, SymCount, SafeGuardEnabled, SafeGuardHigh, SafeGuardLow, SafeGuardSpeed, CheckInterval, TempTolerance`.
* Curve persistence: reads the old `Count`, `try IniDelete` the keys `Low1..High/Speed<oldCount>`, writes `Count = newCurve.Length`, then `LowN/HighN/SpeedN` for `i = 1..newCurve.Length` (an empty `High` writes an empty value).
* Restarts the timer: `SetTimer PollTemp, 0` then `SetTimer PollTemp, g_CheckInterval`.
* If auto: `PollTemp()` then `TrayTip "风扇控制", "已保存并切换到自动温控", 1`; else `SetFan(g_ManualSpeed, true)` then `TrayTip "风扇控制", "已保存并应用手动 <g_ManualSpeed>%", 1`.
* `UpdateTrayTip()`; if the GUI exists, `SetTimer RefreshOverlaySize, -200`.

### 6.8 Status cards — `UpdateCards()` (lines 1431–1461)
No-op unless the GUI has been built (`g_Ui` object with `tempVal`).

* **Card 1 — `CPU 温度`**: `tempStr := (g_LastCpuTemp = -1) ? "--" : (g_LastCpuTemp "°C")`, i.e. `"--"` before the first successful read, otherwise e.g. `"42°C"`. No decimals.
* **Card 2 — `设定档位`**:
  * manual: `"手动 " g_ManualSpeed "%"` → e.g. `手动 45%`
  * smart quiet + guard active: `"兜底 " g_SafeGuardSpeed "%"` → e.g. `兜底 70%`
  * smart quiet: `tag := (A_TickCount < g_FastCoolUntil) ? "快散" : "安静"`, then `tag " " ((g_LastApplied = -1) ? "--" : g_LastApplied "%")` → `快散 51%` or `安静 36%`
  * plain auto: `"自动 " ((g_LastApplied = -1) ? "--" : g_LastApplied "%")` → `自动 80%`
* **Card 3 — `实时转速`**: `(g_FanPct != -1) ? String(g_FanPct) : ((g_LastApplied != -1) ? String(g_LastApplied) : "--")` — a **bare number with no unit and no `%`**; it is the fan percentage, falling back to the last commanded percentage. `g_FanPct` is not shown as RPM.

`UpdateCards()` is called from `SetFan()`, `UpdateTrayTip()`, `BuildConfigGui()`, so it refreshes at every poll (via `UpdateTrayTip`) and at every fan write.

### 6.9 Tray — `InitTray()` (597–612) and `UpdateTrayTip()` (614–643)
`A_TrayMenu.Delete()` then, in order:
1. `显示设置窗口` → `ShowConfigWindow()` (**also the default menu item**, `A_TrayMenu.Default`)
2. separator
3. `切换到自动温控` → `SetAutoMode(1)`
4. `切换到手动模式` → `SetAutoMode(0)`
5. separator
6. `版本 v2.0.0` → `MsgBox("风扇控制 v2.0.0", "版本", "Iconi")`
7. `退出` → `ExitApp()`

Icon: `TraySetIcon "E:\AsusFanControl\icons\fS.ico"` (best-effort `try`); default tooltip at init `A_IconTip := "风扇控制 v2.0.0"`.

`UpdateTrayTip()` builds the tooltip and then calls `UpdateCards()`:
```
temp := g_LastCpuTemp;  tempStr := (temp = -1) ? "?" : temp "°C"
rpmStr := (g_FanPct != -1) ? String(g_FanPct) : ((g_LastApplied != -1) ? String(g_LastApplied) : "?")
modeStr := !g_AutoMode                                   -> "手动 " g_ManualSpeed "%"
         : (g_SmartQuiet && g_SafeGuardActive)           -> "安全兜底 " g_SafeGuardSpeed "%"
         : (g_SmartQuiet && A_TickCount < g_FastCoolUntil) -> "智能安静·快速散热"
         : (g_SmartQuiet)                                -> "智能安静"
         :                                                 -> "自动温控"
A_IconTip := "风扇控制 v2.0.0 (" modeStr ")" . "`nCPU 温度: " tempStr . "`n实时转速: " rpmStr
```
Concrete example: `风扇控制 v2.0.0 (智能安静·快速散热)\nCPU 温度: 63°C\n实时转速: 48`.

### 6.10 Popups / warnings — complete list (verbatim text)
| Trigger | Text | Title / flags |
|---|---|---|
| startup, `AsusFanControl.exe` missing | `找不到 AsusFanControl.exe\nE:\AsusFanControl\AsusFanControl.exe` | title `错误`, `Iconx` |
| `ApplyConfig` with zero valid curve rows | `曲线至少需要一个有效区间` | title `错误`, `Iconx` |
| tray `版本 v...` | `风扇控制 v2.0.0` | title `版本`, `Iconi` |
| guard activated (TrayTip, not a popup) | `安全兜底触发：温度 <t>°C ≥ <high>°C，强制风扇 <speed>%` | TrayTip `风扇控制`, icon 2 |
| guard released (TrayTip) | `温度回落至 <t>°C ≤ <low>°C，恢复智能安静` | TrayTip `风扇控制`, icon 2 |
| mode switch (TrayTip) | `已切换到自动温控` / `已切换到手动模式` | TrayTip `风扇控制`, icon 1 |
| add-row limit (TrayTip) | `已达最大档位数 10` | TrayTip `风扇控制`, icon 1 |
| add-row screen limit (TrayTip) | `屏幕空间不足，无法添加更多档位` | TrayTip `风扇控制`, icon 1 |
| Apply success (TrayTip) | `已保存并切换到自动温控` / `已保存并应用手动 <n>%` | TrayTip `风扇控制`, icon 1 |
| `SetFan` non-silent (dead code) | `已设置为 <n>%` / `设置失败: <e.Message>` | TrayTip `风扇控制`, icon 1 |

There is no validation warning for out-of-range numbers in the edits — bad values are silently replaced by the default or clamped.

---

## 7. Safety behaviour to keep vs. Windows-only behaviour to drop

### 7.1 Behaviour a Linux port MUST preserve (control semantics)
1. **Hard safety guard with hysteresis**: in smart-quiet + guard-enabled mode, once `temp >= SafeGuardHigh` the target becomes exactly `SafeGuardSpeed`, bypassing curve, `QuietFactor`, `FastFactor` and the `MIN_QUIET_SPD` floor; it stays there until `temp <= SafeGuardLow`, then normal control resumes. Clamp on save: `SafeGuardLow` ≥ 30 °C and `SafeGuardLow <= SafeGuardHigh - 2`; `SafeGuardHigh` ∈ [40,120]; `SafeGuardSpeed` ∈ [0,100]. The guard state is in-memory, resets to 0 on mode change and on restart.
2. **Minimum quiet speed = 10 %** (`MIN_QUIET_SPD`): the normal smart-quiet target is `max(round(base*QuietFactor), 10)`. (Note the fast-cool branch has no such floor and is only capped at 100.)
3. **Write hysteresis**: only issue a fan write when `last == -1` or `abs(target - last) > Tolerance` — never rewrite a near-identical value on every poll.
4. **Fast-cool extension**: rising ≥ `RiseThreshold` °C above the minimum of the last `RiseWindow` seconds arms a window of `FastDuration` seconds; a new trigger may only **extend** (`newUntil > FastCoolUntil`), never shorten; on trigger the history is reset to the current sample. Both numbers are seconds in the config/UI and must be multiplied by 1000 to get the ms used for comparison.
5. **Clamp the commanded value to 0..100** and round to an integer before writing (SetFan).
6. **Tolerance/interval floors on save**: `CheckInterval >= 1000` ms, `Tolerance >= 0`, `FastDuration ∈ [10,1800]`, `RiseWindow ∈ [10,1800]`, `RiseThreshold ∈ [1,30]`, `QuietFactor ∈ [0.05,1.00]` (2 dp), `FastFactor ∈ [0.05,5.00]` (2 dp).
7. **Curve semantics**: intervals are half-open `[low, high)`, table sorted ascending by `low`, `high` empty = "and above"; an unmatched temperature falls back to the **last (highest-`low`) row's speed** — including a reading below the lowest row and gaps between rows. A curve with no valid rows on load falls back to `(0,30,30) (30,45,45) (45,60,60) (60,80,80) (80,-,100)`; an edit-time curve with no valid rows must be rejected without saving (`曲线至少需要一个有效区间`).
8. **Curve bounds on save**: `0 ≤ low ≤ 150`, `0 ≤ speed ≤ 100`, `high` empty or `low < high ≤ 150`; invalid rows dropped; rows sorted by `low` before saving; `Count` = number of surviving rows.
9. **Temperature sanity**: accept a reading only when `0 < v < 150`, otherwise treat it as unknown (`-1`). An unknown temperature must not change the fan and must not update the last-known value; a fan-speed read failure must not overwrite the last known value.
10. **Startup with manual mode**: apply the stored `ManualSpeed` immediately at launch.
11. **Manual levels are a fixed set** `[30,45,60,80,100]`; SpeedUp/SpeedDown step to the next/previous level in that set and saturate at 100/30.
12. **Manual speed is persisted** (`ManualSpeed`) and **mode is persisted** (`AutoMode`); switching to manual from the tray/radio does **not** itself apply the manual speed — only selecting a manual level or pressing a hotkey does (do not "fix" this silently if exact parity is wanted).
13. Polling must be re-entrancy-guarded (one poll at a time) and the guard must be released even when a read fails.

### 7.2 Windows-only behaviour that should be dropped
* Elevation/UAC self-restart (`Run('*RunAs ...')`, `A_IsAdmin`).
* `PsExec.exe -accepteula -nobanner -s` and the temp `.bat`/`.txt` stdout-capture trick (`RunAsSystem`) — replace the transport, keep only the parse rules of `--get-cpu-temp` / `--get-fan-speeds` (§4.3/§4.4) or the equivalent Linux sensor source.
* `schtasks /create|/change|/run` and the `AsusFanSet` task, `WScript.Shell` COM, `A_ComSpec`, `Cmd.exe`.
* `AsusFanControl.exe --set-fan-speeds=N` (the vendor tool; on Linux the write must go to the EC/hwmon equivalent).
* Hard-coded `E:\AsusFanControl\...` paths and the UTF-16LE INI format (the *key names, sections, defaults and clamps* must be kept, the encoding need not).
* GDI+ / layered-window symbol overlay (`InitSymbolOverlay`, `RenderSymbolOverlay`, `DestroySymbolOverlay`, `g_SymCount`, `SymEnabled`, `启用符号飘落`, `符号数`) — cosmetic only.
* DWM/acrylic glass (`ApplyGlass`, `DwmSetWindowAttribute`, `SetWindowCompositionAttribute`, `WinSetTransColor` colour-key trick, `ForceRepaint`, `OnEditColor`/`WM_CTLCOLOREDIT`), the borderless window and the `OnNCHitTest` 54-px drag strip.
* `A_TrayMenu` / `TraySetIcon` / `TrayTip` (map to a Linux tray/notification or log), the `icons\fS.ico` asset, `A_TickCount` wrap-around behaviour (a monotonic clock is preferable), DPI awareness calls.
* The decorative colours (`C_*`, `CARD_BGR`, `TEXT_BGR`) and the unused `C_WARN`.
* Dead code: the `if !silent` TrayTips in `SetFan` (every call passes `silent = true`).

### 7.3 Quirks that must be decided explicitly when porting (documented, not fixed silently)
* `RiseWindow` is labelled 秒 but is multiplied by 1000; the live config's `1000` therefore means ~16.7 minutes.
* `FastFactor = 0.85 < 1` in the live config ⇒ the "fast cooling" branch lowers the speed, and it is not subject to the 10 % floor, so it can command very low speeds.
* The third card and the tray's `实时转速` show a percentage even though the label says "rotation speed"; there is no RPM anywhere.
* Curve gaps (as in the live config, rows `[0,35)` and `[40,45)`) make temperatures in the gap resolve to the **hottest** bucket (80 %).
* `LoadConfig` performs no clamping while `ApplyConfig` does, so a hand-edited INI can produce values the UI can never write (e.g. `QuietFactor=99`, `CheckInterval=1`, `Tolerance=-5`).
* A `Count > 10` in the INI loads more than `ROW_MAX` rows into `g_Curve` (used by lookups) but only the first 10 are shown and only `g_CurveRows ≤ 10` are written back on save — the extra rows are silently discarded on the next `应用并保存`.
* Radio-button mode switching leaves `g_SafeGuardActive` untouched, whereas the tray items (`SetAutoMode`) and `ManualSet` clear it.
* `关闭` does not save and does not revert: unsaved edits stay in the hidden controls and are re-applied the next time `应用并保存` is pressed.
