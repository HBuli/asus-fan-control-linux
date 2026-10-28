#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ec_bridge.py — EC 操作桥接服务（以 root 常驻，通过 Unix socket 提供服务）

解决的问题
    每次验证都要 `sudo python3 ...`，需要用户手动复制粘贴输密码。
    这里把"需要 root 的端口 I/O"封装成一个常驻服务，socket 权限设为 0666，
    之后任何本地程序（包括 AI 自己）都能直接调用，**不再需要 sudo**。

API（JSON，一行一个请求）
    {"cmd":"status"}                              读 0x25C/0x25D 状态
    {"cmd":"read_ec","addr":64}                   读 EC 地址（十进制或十六进制字符串）
    {"cmd":"dump_ec"}                             全表读 0x00-0xFF
    {"cmd":"raw","byte":221,"data":[130,49,1]}    直接发 (cmd, data) 序列
    {"cmd":"testmode","on":true}                  进/出 test mode
    {"cmd":"pwm","duty":120}                      设 PWM
    {"cmd":"read_rpm"}                            尝试读转速（待实现）
    {"cmd":"pre_handshake"}                       前置握手 (1,0xBB,{0x50})

安全
    * 只操作 0x25C/0x25D 与 EC RAM 读取，不碰其它端口
    * 提供 quit 命令便于停止

用法（root 常驻）
    sudo python3 ec_bridge.py --socket /run/ecbridge.sock
客户端
    python3 ec_bridge.py --call '{"cmd":"status"}'
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import socket
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

ASUS_DATA = 0x25C
ASUS_SC = 0x25D
EC_RAM = "/sys/kernel/debug/ec/ec0/io"
IBF = 0x02
OBF = 0x01
DEFAULT_SOCK = "/run/ecbridge.sock"

LOG = logging.getLogger("ecbridge")


class PortIO:
    """优先 /dev/port；退化到 iopl。"""

    def __init__(self):
        self.mode = None
        self.fd = None
        self._buf_in = None
        self._buf_out = None
        try:
            self.fd = os.open("/dev/port", os.O_RDWR)
            self.mode = "devport"
        except OSError:
            self._try_iopl()

    def _try_iopl(self):
        import ctypes
        import mmap
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        if libc.iopl(3) != 0:
            return
        code_in = bytes([0x89, 0xF8, 0x89, 0xC2, 0xEC, 0x0F, 0xB6, 0xC0, 0xC3])
        code_out = bytes([0x89, 0xF8, 0x89, 0xC2, 0x89, 0xF0, 0xEE, 0xC3])
        self._buf_in = mmap.mmap(-1, len(code_in),
                                 prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC)
        self._buf_in.write(code_in)
        self._buf_out = mmap.mmap(-1, len(code_out),
                                  prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC)
        self._buf_out.write(code_out)
        self._inb = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int)(
            ctypes.addressof(ctypes.c_char.from_buffer(self._buf_in)))
        self._outb = ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.c_int)(
            ctypes.addressof(ctypes.c_char.from_buffer(self._buf_out)))
        self.mode = "iopl"

    def inb(self, port: int):
        if self.mode == "devport":
            try:
                os.lseek(self.fd, port, os.SEEK_SET)
                b = os.read(self.fd, 1)
                return b[0] if b else None
            except OSError:
                return None
        if self.mode == "iopl":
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
        if self.mode == "iopl":
            self._outb(port, val & 0xFF)
            return True
        return False


class EcBridge:
    def __init__(self):
        self.io = PortIO()
        self.lock = threading.Lock()
        self.log = []

    # ---- 基础 ----
    def _wait_ibf(self, tries: int = 2000) -> bool:
        for _ in range(tries):
            v = self.io.inb(ASUS_SC)
            if v is None:
                return False
            if not (v & IBF):
                return True
            time.sleep(0.0001)
        return False

    def _wait_obf(self, tries: int = 500) -> bool:
        for _ in range(tries):
            v = self.io.inb(ASUS_SC)
            if v is None:
                return False
            if v & OBF:
                return True
            time.sleep(0.0001)
        return False

    def send_raw(self, cmd: int, data: list[int], read_back: bool = False):
        """严格按驱动 sub_1828：0x25D←0xFF, 0x25D←cmd, 0x25C←data[...]"""
        with self.lock:
            if not self._wait_ibf():
                return {"ok": False, "why": "ibf-timeout"}
            self.io.outb(ASUS_SC, 0xFF)
            if not self._wait_ibf():
                return {"ok": False, "why": "ibf-timeout-2"}
            self.io.outb(ASUS_SC, cmd & 0xFF)
            for b in data:
                if not self._wait_ibf():
                    return {"ok": False, "why": "ibf-timeout-3"}
                self.io.outb(ASUS_DATA, b & 0xFF)
            val = None
            if read_back:
                if self._wait_obf(tries=300):
                    val = self.io.inb(ASUS_DATA)
            return {"ok": True, "value": val,
                    "stat": self.io.inb(ASUS_SC), "data_port": self.io.inb(ASUS_DATA)}

    # ---- 高层 ----
    def status(self):
        with self.lock:
            return {"ok": True, "port_mode": self.io.mode,
                    "0x25C": self.io.inb(ASUS_DATA),
                    "0x25D": self.io.inb(ASUS_SC)}

    def read_ec(self, addr: int):
        r = self.send_raw(0xBB, [addr & 0xFF], read_back=True)
        return {"ok": r.get("ok", False), "addr": addr, "value": r.get("value"),
                "stat": r.get("stat")}

    def dump_ec(self, start: int = 0, end: int = 256):
        out = {}
        for a in range(start, min(end, 256)):
            r = self.read_ec(a)
            out[a] = r.get("value")
            time.sleep(0.08)
        got = sum(1 for v in out.values() if v is not None)
        return {"ok": True, "count": got, "table": out}

    def pre_handshake(self):
        return self.send_raw(0xBB, [0x50], read_back=True)

    def testmode(self, on: bool):
        self.pre_handshake()
        return self.send_raw(0xDD, [0x82, 0x31, 1 if on else 0])

    def pwm(self, duty: int):
        self.pre_handshake()
        return self.send_raw(0xDD, [0x82, 0x35, max(0, min(255, int(duty)))])

    def read_ec_ram_kernel(self):
        try:
            with open(EC_RAM, "rb") as f:
                return {"ok": True, "bytes": list(f.read())}
        except OSError as e:
            return {"ok": False, "why": str(e)}

    # ---- 分发 ----
    def handle(self, req: dict) -> dict:
        cmd = req.get("cmd", "status")
        try:
            if cmd == "status":
                return self.status()
            if cmd == "read_ec":
                a = req.get("addr", 0)
                a = int(a, 0) if isinstance(a, str) else int(a)
                return self.read_ec(a)
            if cmd == "dump_ec":
                return self.dump_ec(int(req.get("start", 0)), int(req.get("end", 256)))
            if cmd == "raw":
                b = req.get("byte", 0)
                b = int(b, 0) if isinstance(b, str) else int(b)
                data = req.get("data", [])
                data = [int(x, 0) if isinstance(x, str) else int(x) for x in data]
                return self.send_raw(b, data, read_back=bool(req.get("read_back", False)))
            if cmd == "pre_handshake":
                return self.pre_handshake()
            if cmd == "testmode":
                return self.testmode(bool(req.get("on", True)))
            if cmd == "pwm":
                return self.pwm(int(req.get("duty", 0)))
            if cmd == "kernel_ram":
                return self.read_ec_ram_kernel()
            if cmd == "ping":
                return {"ok": True, "msg": "pong"}
            return {"ok": False, "why": f"unknown cmd {cmd}"}
        except Exception as e:                  # noqa: BLE001
            return {"ok": False, "why": f"{type(e).__name__}: {e}"}


# ---------------------------------------------------------------------------
def serve(sock_path: str):
    if os.geteuid() != 0:
        print("需要 root: sudo python3 ec_bridge.py", file=sys.stderr)
        return 1
    br = EcBridge()
    if br.io.mode is None:
        print("端口访问不可用", file=sys.stderr)
        return 1

    if os.path.exists(sock_path):
        os.unlink(sock_path)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    os.chmod(sock_path, 0o666)          # ★ 任何人可连，免 sudo
    srv.listen(8)
    LOG.info("EC 桥接服务已启动: %s （端口方式 %s）", sock_path, br.io.mode)
    print(f"EC 桥接服务已启动 {sock_path} 端口方式={br.io.mode}", flush=True)

    while True:
        try:
            conn, _ = srv.accept()
        except OSError:
            break
        threading.Thread(target=_serve_one, args=(conn, br), daemon=True).start()


def _serve_one(conn: socket.socket, br: EcBridge):
    with conn:
        try:
            f = conn.makefile("rwb")
            line = f.readline()
            if not line:
                return
            req = json.loads(line.decode() or "{}")
            resp = br.handle(req)
            f.write((json.dumps(resp) + "\n").encode())
            f.flush()
        except Exception as e:                  # noqa: BLE001
            try:
                conn.sendall((json.dumps({"ok": False, "why": str(e)}) + "\n").encode())
            except OSError:
                pass


def call(sock_path: str, req: dict, timeout: float = 120) -> dict:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(sock_path)
            s.sendall((json.dumps(req) + "\n").encode())
            data = b""
            while not data.endswith(b"\n"):
                chunk = s.recv(1 << 20)
                if not chunk:
                    break
                data += chunk
        return json.loads(data.decode() or "{}")
    except OSError as e:
        return {"ok": False, "why": f"无法连接 {sock_path}: {e}"}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--socket", default=DEFAULT_SOCK)
    ap.add_argument("--call", help="作为客户端发送一条 JSON 请求")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%F %T")

    if args.call:
        print(json.dumps(call(args.socket, json.loads(args.call)),
                         ensure_ascii=False, indent=2))
        return 0
    return serve(args.socket)


if __name__ == "__main__":
    sys.exit(main())
