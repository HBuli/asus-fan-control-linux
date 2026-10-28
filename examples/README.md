# 示例配置

本目录存放的是**实机在用的配置**，可直接复制到 `/etc/asusfan/config.ini`。

## config.ini

当前这套参数：

| 参数 | 值 | 说明 |
|---|---|---|
| `QuietFactor` | 0.80 | 智能安静倍率（曲线值 × 0.80）|
| `FastFactor` | 1.10 | 快速升温倍率（封顶 100%）|
| `FastDuration` | 120 | 快散持续时间（秒）|
| `SymEnabled` | 0 | 对称曲线（关闭）|
| `SafeGuardHigh` | 80 | 高温兜底触发温度 |
| `SafeGuardSpeed` | 90 | 兜底转速 |
| `Count` | 7 | 曲线段数 |

曲线：

```
0~40   → 30%
40~45  → 35%
45~50  → 40%
50~60  → 45%
60~65  → 50%
65~70  → 55%
70~75  → 60%
```

## 权限要求

GUI 需要能写这个文件，否则保存会失败（旧版本还会静默写到用户目录）：

```bash
sudo chown $USER /etc/asusfan/config.ini
```
