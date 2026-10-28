"""asusfan — 华硕笔记本风扇控制（Linux 移植版）

从 Windows 版 AsusFanControl + AutoHotkey(FS.ahk) 移植：
  * asusfan.hw     硬件抽象层（hwmon / EC / ASUS WMI / acpi_call 自动探测）
  * asusfan.engine 控制引擎（曲线、智能安静、快散、高温兜底）
  * asusfan.daemon 常驻服务（root，Unix socket API）
  * asusfan.gui    图形控制窗口（原生窗口 / 本地网页）
  * asusfan.cli    命令行
"""
__version__ = "1.0.0"
