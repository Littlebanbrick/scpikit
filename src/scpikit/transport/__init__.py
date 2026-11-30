"""连接层:把一次 SCPI 会话抽象成 write / query / query_block。

上层驱动只依赖 BaseTransport,不关心底层是 LAN raw socket 还是 USB USBTMC。
"""

from ..errors import TransportError
from .base import DEFAULT_TIMEOUT, BaseTransport
from .tcp import RIGOL_SOCKET_PORT, TcpTransport, probe_socket, scan_subnet
from .usbtmc import UsbtmcTransport

def open_rigol_transport(
    *, host: str | None = None, node: str | None = None, port: int = RIGOL_SOCKET_PORT
) -> BaseTransport:
    """按配置开一条通道,连不上就明确报错。

    生产环境(无人值守)传 ``host``;实验室台架调试可传 ``node``。
    """
    if host:
        return TcpTransport(host, port=port)
    if node:
        return UsbtmcTransport(node)
    raise TransportError("必须指定 host(LAN)或 node(USB)其中之一")


__all__ = [
    "DEFAULT_TIMEOUT",
    "RIGOL_SOCKET_PORT",
    "BaseTransport",
    "TcpTransport",
    "TransportError",
    "UsbtmcTransport",
    "open_rigol_transport",
    "probe_socket",
    "scan_subnet",
]
