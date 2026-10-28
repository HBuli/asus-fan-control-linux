#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ec_port.py — 通过 I/O 端口直接操作 EC 命令口（0x62/0x66）

为什么需要它
    Windows 侧反汇编已确认最终机制：
        AsusSAIO.sys 用 in/out 指令直接读写 EC 端口 0x62(数据) / 0x66(命令)
        PWM 命令: (group=3, cmd=0xDD, data={0x82,0x35,duty})
        钥匙:     SetFanTestMode(1)
    而 Linux 的 ec_sys **只映射 EC RAM**，不暴露命令口 → 必须自己发端口 I/O。

    内核 acpi_ec 也占着这对端口（/proc/ioports 里是 "EC data"/"EC cmd"），
    所以必须先探测：我们能不能用、会不会与内核冲突。

EC 命令口协议（标准 ACPI EC，Windows 驱动用的也是这个）
    0x66 = 命令/状态口 (EC_SC)
        写 0x80  → 读 EC RAM 一个字节
        写 0x81  → 写 EC RAM 一个字节
        位 0 (OBF) = 输出缓冲满，可以读 0x62
        位 1 (IBF) = 输入缓冲满，忙，不要写
    0x62 = 数据口 (EC_DATA)

安全设计
    本脚本分三级，默认只做前两级（只读/友好）：
      L1: 状态端口探测（只读 0x66）
      L2: 标准 EC 读命令 0x80（只读 EC RAM，与 ec_sys 交叉验证）
      L3: 写命令（含 PWM）—— 需要 --write 显式开启
    每级都要先通过前一级。

用法
    sudo python3 ec_port.py                 # L1 + L2（安全）
    sudo python3 ec_port.py --write-ram     # 额外测试标准 0x81 写 RAM
    sudo python3 ec_port.py --pwm 120       # 危险：尝试 AsusSAIO 格式写 PWM
"""

from __future__ import annotations

import ctypes
import mmap
import os
import sys
import time

DEVPORT = "/dev/port"
EC_RAM = "/sys/kernel/debug/ec/ec0/io"

# 端口对可配置：
#   内核 acpi_ec / ec_sys 用的是 0x62(数据)/0x66(命令)
#   ASUS AsusSAIO.sys 驱动用的是 0x25C(数据)/0x25D(命令)  ← Windows 走这条
# 反汇编确认：命令字节写 0x25D、数据字节写 0x25C、结果从 0x25C 读
PORT_SETS = {
    "acpi": (0x62, 0x66),       # (数据, 命令)
    "asus": (0x25C, 0x25D),
}
EC_DATA, EC_SC = PORT_SETS["acpi"]

OBF = 0x01      # 输出缓冲满
IBF = 0x02      # 输入缓冲满

libc = ctypes.CDLL("libc.so.6", use_errno=True)


# ---------------------------------------------------------------------------
# 端口访问：优先 /dev/port（内核代理，安全），退化为 iopl(3) + 内联指令
# ---------------------------------------------------------------------------
class PortIO:
    """端口访问。

    优先 /dev/port（走内核代理，不会段错误）；
    仅在不可用时才用 iopl(3) + 内联 in/out 指令。

    教训：iopl 方式必须**持有 mmap 对象的引用**，否则函数返回后 mmap 被 GC
    回收，而可调用对象仍指向已释放的内存 → 一读端口就 segfault。
    """

    def __init__(self):
        self.mode = None
        self.fd = None
        self._inb = None
        self._outb = None
        self._buf_in = None      # ★ 必须保留引用，否则 segfault
        self._buf_out = None     # ★
        self._try_devport()      # 优先
        if self.mode is None:
            self._try_iopl()

    # -- /dev/port 方式（优先）----------------------------------------------
    def _try_devport(self):
        try:
            self.fd = os.open(DEVPORT, os.O_RDWR)
            self.mode = "devport"
        except OSError:
            self.mode = None

    # -- iopl 方式（后备）---------------------------------------------------
    def _try_iopl(self):
        try:
            if libc.iopl(3) != 0:
                return
        except Exception:                       # noqa: BLE001
            return
        # in al, dx  : mov eax,edi / mov edx,eax / in al,dx / movzx eax,al / ret
        code_in = bytes([0x89, 0xF8, 0x89, 0xC2, 0xEC, 0x0F, 0xB6, 0xC0, 0xC3])
        # out dx, al : mov eax,edi / mov edx,eax / mov eax,esi / out dx,al / ret
        code_out = bytes([0x89, 0xF8, 0x89, 0xC2, 0x89, 0xF0, 0xEE, 0xC3])
        try:
            self._buf_in = mmap.mmap(
                -1, len(code_in), prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC)
            self._buf_in.write(code_in)
            self._buf_out = mmap.mmap(
                -1, len(code_out), prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC)
            self._buf_out.write(code_out)
            self._inb = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int)(
                ctypes.addressof(ctypes.c_char.from_buffer(self._buf_in)))
            self._outb = ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.c_int)(
                ctypes.addressof(ctypes.c_char.from_buffer(self._buf_out)))
            self.mode = "iopl"
        except Exception:                       # noqa: BLE001
            self._buf_in = self._buf_out = None
            self._inb = self._outb = None

    def inb(self, port: int) -> int | None:
        if self.mode == "devport":
            try:
                os.lseek(self.fd, port, os.SEEK_SET)
                b = os.read(self.fd, 1)
                return b[0] if b else None
            except OSError:
                return None
        if self.mode == "iopl" and self._inb is not None:
            return self._inb(port)
        return None

    def outb(self, port: int, val: int) -> bool:
        if self.mode == "devport":
            try:
                os.lseek(self.fd, port, os.SEEK_SET)
                os.write(self.fd, bytes([val & 0xFF]))
                return True
            except OSError:
                return False
        if self.mode == "iopl" and self._outb is not None:
            self._outb(port, val & 0xFF)
            return True
        return False

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


# ---------------------------------------------------------------------------
# EC 协议
# ---------------------------------------------------------------------------
class Ec:
    def __init__(self, io: PortIO, data_port: int = EC_DATA, cmd_port: int = EC_SC):
        self.io = io
        self.DATA = data_port
        self.SC = cmd_port

    def wait_ibf_clear(self, tries: int = 2000, delay: float = 0.0002) -> bool:
        for _ in range(tries):
            v = self.io.inb(self.SC)
            if v is None:
                return False
            if not (v & IBF):
                return True
            time.sleep(delay)
        return False

    def wait_obf_set(self, tries: int = 2000, delay: float = 0.0002) -> bool:
        for _ in range(tries):
            v = self.io.inb(self.SC)
            if v is None:
                return False
            if v & OBF:
                return True
            time.sleep(delay)
        return False

    def read_ram(self, addr: int) -> int | None:
        """标准 EC 读：0x80 + 地址 → 读数据"""
        if not self.wait_ibf_clear():
            return None
        self.io.outb(self.SC, 0x80)
        if not self.wait_ibf_clear():
            return None
        self.io.outb(self.DATA, addr & 0xFF)
        if not self.wait_obf_set():
            return None
        return self.io.inb(self.DATA)

    def write_ram(self, addr: int, val: int) -> bool:
        """标准 EC 写：0x81 + 地址 + 数据"""
        if not self.wait_ibf_clear():
            return False
        self.io.outb(self.SC, 0x81)
        if not self.wait_ibf_clear():
            return False
        self.io.outb(self.DATA, addr & 0xFF)
        if not self.wait_ibf_clear():
            return False
        self.io.outb(self.DATA, val & 0xFF)
        return True


def ec_ram_ref() -> bytes | None:
    """内核 ec_sys 的全量 EC RAM（用于交叉验证）。"""
    try:
        with open(EC_RAM, "rb") as f:
            return f.read()
    except OSError:
        return None


# ---------------------------------------------------------------------------
def main() -> int:
    argv = sys.argv[1:]
    do_write_ram = "--write-ram" in argv
    pwm = None
    if "--pwm" in argv:
        i = argv.index("--pwm")
        try:
            pwm = int(argv[i + 1])
        except (IndexError, ValueError):
            print("--pwm 需要数值 0..255", file=sys.stderr)
            return 2

    if os.geteuid() != 0:
        print("需要 root: sudo python3 ec_port.py", file=sys.stderr)
        return 1

    print("=" * 74)
    print("EC 命令口（0x62/0x66）直接访问探测")
    print("=" * 74)

    io = PortIO()
    print(f"\n[0] 端口访问方式: {io.mode or '不可用'}")
    if io.mode is None:
        print("""
  ✗ iopl(3) 和 /dev/port 都不可用。

  可能原因与对策：
    * 容器/沙箱限制了 iopl → 换真实终端
    * /dev/port 权限不足 → 确认是 root
    * 内核 lockdown 模式 → 检查 /sys/kernel/security/lockdown
        """)
        return 1
    print(f"    （iopl 方式直接执行 in/out 指令；devport 方式走内核代理）")

    # 检查内核 lockdown
    try:
        lock = open("/sys/kernel/security/lockdown").read().strip()
        print(f"    内核 lockdown 状态: {lock}")
        if "[integrity]" in lock or "[confidentiality]" in lock:
            print("    !! lockdown 生效时 iopl/devport 可能被阻止")
    except OSError:
        pass

    ec = Ec(io)

    # ---- L1: 状态端口 ----
    print("\n[L1] 读状态端口 0x66（应为 0x00 或 0x01/0x03，不应为 0xFF）")
    vals = []
    for i in range(8):
        v = io.inb(EC_SC)
        vals.append(v)
        print(f"    [{i}] 0x66 = {('0x%02X' % v) if v is not None else 'None'}"
              f"  (IBF={((v or 0) >> 1) & 1}, OBF={(v or 0) & 1})")
        time.sleep(0.02)
    good = [v for v in vals if v is not None]
    if not good:
        print("  ✗ 状态端口读不到值 → 端口访问被阻止")
        io.close()
        return 1
    if all(v == 0xFF for v in good):
        print("  ✗ 一直返回 0xFF → 该端口无设备响应")
        io.close()
        return 1
    print(f"  ✓ 状态端口可读: {[hex(v) for v in good]}")

    # ---- L2: 标准 EC 读，与 ec_sys 交叉验证 ----
    print("\n[L2] 标准 EC 读命令 0x80，与内核 ec_sys 交叉验证")
    ref = ec_ram_ref()
    if ref is None:
        print("    读不到 /sys/kernel/debug/ec/ec0/io（未 modprobe ec_sys write_support=1？）")
        print("    仍会尝试端口读，但无法交叉验证")
    else:
        print(f"    参考: ec_sys 读到 {len(ref)} 字节")

    test_addrs = [0x00, 0x01, 0x02, 0x03, 0x10, 0x11, 0x40, 0x41, 0x42, 0x50, 0x61, 0x70]
    ok_cnt = 0
    for a in test_addrs:
        v = ec.read_ram(a)
        r = ref[a] if ref and a < len(ref) else None
        mark = ""
        if v is not None and r is not None:
            if v == r:
                mark = "  ✓ 与 ec_sys 一致"
                ok_cnt += 1
            else:
                mark = f"  ✗ 不一致 (ec_sys=0x{r:02X})"
        elif v is not None:
            mark = "  (无参考)"
        print(f"    端口读 EC[0x{a:02X}] = {('0x%02X' % v) if v is not None else 'None'}{mark}")

    if ref is not None and ok_cnt == 0:
        print("  ✗ 一个都没对上 → 端口访问虽然能读，但语义与 ec_sys 不同（可能是另一套接口）")
    elif ok_cnt >= 3:
        print(f"  ✓ {ok_cnt}/{len(test_addrs)} 个地址与 ec_sys 完全一致 → 同一个 EC，可以用端口发命令！")
        print("    >>> 这意味着我们可以复现 Windows 的 EC 命令序列")

    # ---- L3a: 标准写 RAM ----
    if do_write_ram:
        print("\n[L3a] 标准 EC 写命令 0x81（写回原值，幂等，用于验证写通路）")
        for a in (0x61,):          # QFAN：已知不影响转速，安全
            old = ec.read_ram(a)
            if old is None:
                print(f"    0x{a:02X}: 读失败，跳过")
                continue
            w = ec.write_ram(a, old)
            time.sleep(0.05)
            nv = ec.read_ram(a)
            print(f"    0x{a:02X}: 原值 0x{old:02X} → 写回 {old} → 读回 "
                  f"{('0x%02X' % nv) if nv is not None else 'None'}"
                  f"  {'✓' if nv == old else '✗'}")

    # ---- L3b: PWM（危险，需显式指定）----
    if pwm is not None:
        print(f"\n[L3b] 尝试 AsusSAIO 格式写 PWM = {pwm}（危险操作）")
        print("    目标: 复现 (group=3, cmd=0xDD, data={0x82,0x35,duty})")
        print("    在端口层面对应的 EC 命令序列尚未确定 ——")
        print("    已知 data 前两字节 0x82/0x35 是 EC 命令字节，需要先确定:")
        print("      * 是否要先发 SetFanTestMode 命令（钥匙）")
        print("      * 0x82/0x35 如何映射到 0x66/0x62 的写序列")
        print()
        print("    当前先做**无害探测**：给 EC 发自定义命令 0x82，观察 0x62 的响应")
        if not ec.wait_ibf_clear():
            print("    EC 忙，跳过")
        else:
            io.outb(EC_SC, 0x82)
            time.sleep(0.05)
            st = io.inb(EC_SC)
            print(f"    写 0x66=0x82 后状态 = {('0x%02X' % st) if st is not None else 'None'}")
            if st is not None and (st & OBF):
                d = io.inb(EC_DATA)
                print(f"    0x62 有数据可读: 0x{d:02X}")
            else:
                print("    无数据返回（该命令可能不是这样用的）")
            # 继续发 0x35
            if ec.wait_ibf_clear():
                io.outb(EC_DATA, 0x35)
                time.sleep(0.05)
                st2 = io.inb(EC_SC)
                print(f"    写 0x62=0x35 后状态 = {('0x%02X' % st2) if st2 is not None else 'None'}")
                if st2 is not None and (st2 & OBF):
                    d = io.inb(EC_DATA)
                    print(f"    0x62 读出: 0x{d:02X}")

    io.close()

    print("\n" + "=" * 74)
    print("结论")
    print("=" * 74)
    if ok_cnt >= 3:
        print("""
  ✓ 端口 I/O 可用，且与内核 ec_sys 读到的是同一个 EC。

  下一步（按报告建议）：
    1) 用端口 I/O 逐字节 dump EC RAM，在 **test mode 下**定位:
         - PWM 寄存器（0..255，Windows 实测 0→0 RPM、255→3401 RPM）
         - RPM 读取寄存器
         - test mode 使能寄存器
       （Windows 在 test mode 下读 EC 会阻塞，Linux 的端口直读不受此限制）
    2) 复现 (group=3, cmd=0xDD, data={0x82,0x35,duty}) 的端口序列
       —— 需要继续反汇编 AsusSAIO.sys 把 group/cmd 映射成实际端口写
    3) 找到钥匙（test mode 使能）后，即可在 Linux 实现完整转速控制
""")
    else:
        print("""
  ✗ 端口读取结果与 ec_sys 不一致，说明不能简单地用 0x80 命令读。

  可能原因：
    * EC 命令口需要先解锁（某些华硕机型要发特定命令序列）
    * 0x62/0x66 被内核 acpi_ec 独占，我们的访问被丢弃
    * 该 EC 的读命令不是 0x80

  对策：先只做 L1（状态端口可读已经说明端口存在），
        再用 --write-ram 试探写通路，或用 strace/内核日志观察冲突。
""")
    return 0


if __name__ == "__main__":
    sys.exit(main())
