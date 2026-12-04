"""连接层:把一次 SCPI 会话抽象成 write / query / query_block。

当前只支持 LAN raw socket —— 三台仪器(RIGOL MHO954 / DG5071 / DP1308A)都带
以太网口,一台交换机即可全部接入,不需要 USB。

USB USBTMC 的实现曾经存在,但因应答错位无法稳定工作而删除(原因见
`docs/排错.md` 的「为什么只走 LAN」)。若确有需要恢复:
    git show f69b7af:src/scpikit/transport/usbtmc.py > /tmp/usbtmc.py
"""

from ..errors import TransportError
from .base import DEFAULT_TIMEOUT, BaseTransport
from .tcp import RIGOL_SOCKET_PORT, TcpTransport, probe_socket, scan_subnet


def open_transport(host: str, port: int = RIGOL_SOCKET_PORT) -> BaseTransport:
    """开一条 LAN 通道。地址写错就明确报错,不静默重试。"""
    return TcpTransport(host, port=port)


__all__ = [
    "DEFAULT_TIMEOUT",
    "RIGOL_SOCKET_PORT",
    "BaseTransport",
    "TcpTransport",
    "TransportError",
    "open_transport",
    "probe_socket",
    "scan_subnet",
]
