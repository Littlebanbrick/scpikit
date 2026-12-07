"""连接层:把一次 SCPI 会话抽象成 write / query / query_block。

只支持 LAN raw socket(``TcpTransport``):TCP 上直接跑 SCPI 文本。
MHO954 用 5555、SDG3162X 用 5025。

(曾为只支持 VXI-11 的 DP1308A 实现过一个 ONC RPC 客户端。该机已弃用、
换为支持 raw socket 的 DP2031,相关代码一并删除,需要时从 git 历史取回。)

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
