"""传输层基类:一次 SCPI 会话的读写语义。

关键点(都是踩过/差点踩过的坑):

1. **IEEE 488.2 块数据**。示波器回波形时不是回一行文本,而是
   ``#800001000`` + 二进制体。忘了剥头,波形会整体错位。
2. **超时必须显式**。无人值守时卡死比报错更糟 —— 卡死没人知道,
   报错还能进日志。
3. **不要假设"一问一答"**。写指令(如 ``:SINGle``)没有回包,
   所以 write 与 query 必须分开,不能合并成"发完就读"。
"""

from __future__ import annotations

import abc
import time

from ..errors import TransportError, TransportTimeout

DEFAULT_TIMEOUT: float = 5.0
_TERM = b"\n"


class BaseTransport(abc.ABC):
    """SCPI 会话基类。

    子类只需实现三个钩子:

    * :meth:`_send` —— 把字节丢给对方(不等待)
    * :meth:`_recv` —— 最多等 ``timeout`` 秒取一批字节,超时返回 ``b""``
    * :meth:`_close` —— 断开
    """

    terminator: bytes = _TERM

    def __init__(self) -> None:
        self._buf = bytearray()
        self._closed = False

    # ------------------------------------------------------------------ 钩子
    @abc.abstractmethod
    def _send(self, data: bytes) -> None: ...

    @abc.abstractmethod
    def _recv(self, timeout: float) -> bytes:
        """最多等待 ``timeout`` 秒;超时返回 ``b""``;对端断开应抛异常。"""

    @abc.abstractmethod
    def _close(self) -> None: ...

    # ------------------------------------------------------------------ 生命周期
    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._close()

    def __enter__(self) -> "BaseTransport":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _check_open(self) -> None:
        if self._closed:
            raise TransportError("连接已关闭,不能再收发数据")

    # ------------------------------------------------------------------ 收发
    def write(self, command: str, timeout: float = DEFAULT_TIMEOUT) -> None:
        """发送一条指令,不读取回包。"""
        del timeout  # 写指令不等回包;保留参数是为了接口对称
        self._check_open()
        self._send(command.encode("ascii", "replace") + self.terminator)

    def query(self, command: str, timeout: float = DEFAULT_TIMEOUT) -> str:
        """发送查询并读回一行文本。"""
        self.write(command)
        return self.read_line(timeout)

    def write_many(self, commands: list[str], timeout: float = DEFAULT_TIMEOUT) -> None:
        """把多条设置合成一条消息发送(SCPI 用 `;` 串联)。

        实测 MHO954:**链式设置各项都会生效**。但要注意收益有限 —— 仪器是
        **逐条执行**的,每条仍有约 30 ms 处理时间。链式省掉的是往返,不是处理。
        """
        if not commands:
            return
        self.write(";".join(commands), timeout=timeout)

    def query_many(
        self, commands: list[str], timeout: float = DEFAULT_TIMEOUT
    ) -> list[str]:
        """一次问多项,返回按顺序拆开的回读值。

        实测 MHO954 的应答是**一行、分号隔开**。
        值个数对不上时立刻报错,绝不错位赋值 —— 错位的数值比没有数值更危险。
        """
        if not commands:
            return []
        line = self.query(";".join(commands), timeout=timeout)
        parts = [part.strip() for part in line.split(";")]
        if len(parts) != len(commands):
            raise TransportError(
                f"链式查询回读了 {len(parts)} 项,期望 {len(commands)} 项:{line!r}。"
                f"该型号可能不支持这条指令链式查询,请退回逐条查询。"
            )
        return parts

    def query_block(self, command: str, timeout: float = DEFAULT_TIMEOUT) -> bytes:
        """发送查询并读回一个 IEEE 488.2 块。"""
        self.write(command)
        return self.read_block(timeout)

    def read_line(self, timeout: float = DEFAULT_TIMEOUT) -> str:
        """读一行,去掉行尾并解码为文本。"""
        self._check_open()
        deadline = time.monotonic() + timeout
        while True:
            idx = self._buf.find(self.terminator)
            if idx >= 0:
                line = bytes(self._buf[:idx])
                del self._buf[: idx + len(self.terminator)]
                return line.decode("ascii", "replace").strip()
            self._need_bytes(1, deadline, "文本回包")

    def read_block(self, timeout: float = DEFAULT_TIMEOUT) -> bytes:
        """读一个 IEEE 488.2 块,返回纯二进制体。"""
        self._check_open()
        deadline = time.monotonic() + timeout

        self._need_bytes(1, deadline, "块头")
        if self._buf[0:1] != b"#":
            raise TransportError(
                f"期望块头 '#',实际收到 {bytes(self._buf[:16])!r} —— "
                "仪器回的可能是错误信息或文本,而不是波形数据"
            )
        self._need_bytes(2, deadline, "长度位")
        n_digits = int(chr(self._buf[1]))
        if not 1 <= n_digits <= 9:
            raise TransportError(f"块长度位数非法:{n_digits}")
        head_len = 2 + n_digits
        self._need_bytes(head_len, deadline, "块长度")
        try:
            payload_len = int(self._buf[2:head_len].decode("ascii"))
        except ValueError as exc:
            raise TransportError(f"块长度字段不是数字:{bytes(self._buf[2:head_len])!r}") from exc

        total = head_len + payload_len
        self._need_bytes(total, deadline, f"块数据({payload_len} 字节)")
        data = bytes(self._buf[head_len:total])
        del self._buf[:total]

        # 部分仪器在块尾多补一个换行,顺手吃掉,免得污染下一行的读取
        if self._buf[: len(self.terminator)] == self.terminator:
            del self._buf[: len(self.terminator)]
        return data

    # ------------------------------------------------------------------ 内部
    def _need_bytes(self, n: int, deadline: float, what: str) -> None:
        while len(self._buf) < n:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TransportTimeout(
                    f"等待{what}超时({n} 字节,已有 {len(self._buf)} 字节)"
                )
            chunk = self._recv(remaining)
            if chunk:
                self._buf += chunk

    # ------------------------------------------------------------------ 诊断
    def drain(self) -> None:
        """丢弃缓冲区里的残留字节。

        上一条指令被强杀(例如 shell 里 ``timeout`` 砍掉 ``cat``)时,
        驱动层可能留下半截事务,导致后续查询全部失声。换 trial 前清一次。
        """
        self._buf.clear()

    def pending_bytes(self) -> int:
        return len(self._buf)
