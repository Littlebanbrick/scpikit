"""LAN raw socket 通道。

RIGOL 示波器在 5555 端口上直接接受 SCPI 文本:不需要 VISA、不需要驱动、
不需要装任何东西。断线只需重新 connect,这也是它成为无人值守首选的原因 ——
没有任何内核态状态可能被搞脏。
"""

from __future__ import annotations

import select
import socket
import threading
import time

from ..errors import TransportError
from .base import BaseTransport

RIGOL_SOCKET_PORT = 5555


class TcpTransport(BaseTransport):
    """LAN raw socket。

    RIGOL 示波器在 5555 端口上直接接受 SCPI 文本,不需要 VISA、
    不需要驱动、不需要装任何东西。断线只需重新 connect,这也让它
    成为无人值守的首选:没有任何内核态状态可能被搞脏。
    """

    def __init__(
        self,
        host: str,
        port: int = RIGOL_SOCKET_PORT,
        connect_timeout: float = 5.0,
        recv_size: int = 1 << 16,
    ) -> None:
        super().__init__()
        self.host = host
        self.port = port
        self._recv_size = recv_size
        try:
            self._sock = socket.create_connection((host, port), timeout=connect_timeout)
        except OSError as exc:
            raise TransportError(f"连接 {host}:{port} 失败:{exc}") from exc
        self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def _send(self, data: bytes) -> None:
        try:
            self._sock.sendall(data)
        except OSError as exc:
            raise TransportError(f"发送失败({self.host}:{self.port}):{exc}") from exc

    def _recv(self, timeout: float) -> bytes:
        try:
            ready, _, _ = select.select([self._sock], [], [], timeout)
        except OSError as exc:
            raise TransportError(f"等待数据失败:{exc}") from exc
        if not ready:
            return b""
        try:
            chunk = self._sock.recv(self._recv_size)
        except OSError as exc:
            raise TransportError(f"接收失败:{exc}") from exc
        if not chunk:
            raise TransportError(f"对端关闭了连接({self.host}:{self.port})")
        return chunk

    def _close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def __repr__(self) -> str:
        return f"TcpTransport({self.host}:{self.port})"


def probe_socket(host: str, port: int = RIGOL_SOCKET_PORT, timeout: float = 2.0) -> bool:
    """快速探测某个 IP 上 5555 端口是否开放,用于批量找仪器。"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def scan_subnet(prefix: str = "192.168.1.", port: int = RIGOL_SOCKET_PORT,
                timeout: float = 0.3, first: int = 1, last: int = 254) -> list[str]:
    """扫描一个 /24 网段的 SCPI 端口,返回开放的主机列表。

    接上网线后用它找示波器,免得靠猜 IP。纯标准库,多线程并发。
    """
    found: list[str] = []
    lock = threading.Lock()

    def check(i: int) -> None:
        host = f"{prefix}{i}"
        if probe_socket(host, port, timeout):
            with lock:
                found.append(host)

    threads = [threading.Thread(target=check, args=(i,), daemon=True)
               for i in range(first, last + 1)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + timeout * 4
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))
    return sorted(found, key=lambda h: int(h.rsplit(".", 1)[-1]))


__all__ = ["RIGOL_SOCKET_PORT", "TcpTransport", "probe_socket", "scan_subnet"]
