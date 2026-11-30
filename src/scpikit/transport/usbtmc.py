"""USB USBTMC 通道。

走内核 usbtmc 驱动暴露的字符设备。这条路上有两个已验证的坑,见类文档。
"""

from __future__ import annotations

import os
import queue
import threading

from ..errors import TransportError
from .base import BaseTransport


class UsbtmcTransport(BaseTransport):
    """USB USBTMC,走内核 usbtmc 驱动暴露的字符设备。

    踩过的坑(务必保留这些设计):

    1. **``select()`` 在这条路上不可靠**。实测:节点可读性一直报为
       "不可读",而同期 ``cat`` 能立刻拿到 ``*IDN?`` 的回包。
       所以这里不碰 ``select``,改用**常驻读线程 + 阻塞 read**,
       线程把字节塞进队列,主线程只管带超时地取。
    2. **读操作被强杀会污染设备状态**。用 ``timeout`` 砍掉 ``cat``
       之后,后续 Python 查询连续失声三次。所以正常路径上绝不强杀,
       一切读都走带超时保护的线程,并在换 trial 前 :meth:`drain`。
    3. ``USBTMC_IOCTL_CLEAR`` 的正确常量是 ``_IO('U', 2)`` = ``0x5502``。
       (早期版本误写成 0x255,静默失效,白白排查了一轮。)
    """

    USBTMC_IOCTL_CLEAR = 0x5502  # _IO('U', 2)

    def __init__(self, node: str = "/dev/usbtmc1") -> None:
        super().__init__()
        self.node = node
        try:
            self._fd = os.open(node, os.O_RDWR | os.O_NOCTTY)
        except FileNotFoundError as exc:
            raise TransportError(f"找不到 USB 设备节点 {node}") from exc
        except PermissionError as exc:
            raise TransportError(
                f"没有权限打开 {node}。加一条 udev 规则即可:\n"
                '  echo \'SUBSYSTEM=="usbmisc", KERNEL=="usbtmc*", MODE="0666"\' '
                "| sudo tee /etc/udev/rules.d/99-usbtmc.rules\n"
                "  sudo udevadm control --reload-rules && sudo udevadm trigger"
            ) from exc

        self._queue: queue.Queue[bytes | BaseException | None] = queue.Queue()
        self._stop = threading.Event()
        self._reader = threading.Thread(
            target=self._read_loop, name=f"usbtmc-reader{node}", daemon=True
        )
        self._reader.start()

    # ------------------------------------------------------------------ 读线程
    def _read_loop(self) -> None:
        while not self._stop.is_set():
            try:
                chunk = os.read(self._fd, 1 << 16)  # 阻塞读,天然等数据
            except OSError as exc:
                self._queue.put(exc)
                return
            if chunk:
                self._queue.put(chunk)
            else:
                # 读到 0 字节通常意味着设备被拔掉
                self._queue.put(TransportError("USB 设备已断开"))
                return

    def _send(self, data: bytes) -> None:
        try:
            os.write(self._fd, data)
        except OSError as exc:
            raise TransportError(f"USB 写入失败:{exc}") from exc

    def _recv(self, timeout: float) -> bytes:
        try:
            item = self._queue.get(timeout=timeout)
        except queue.Empty:
            return b""
        if isinstance(item, BaseException):
            raise TransportError(f"USB 读取线程异常:{item}") from item
        return item if item is not None else b""

    # ------------------------------------------------------------------ 生命周期
    def clear(self) -> bool:
        """清掉驱动里残留的未完成事务。失败时返回 False 而不是抛出。

        换 trial 前调用一次,能显著降低"查询失声"的概率。
        """
        try:
            import fcntl

            fcntl.ioctl(self._fd, self.USBTMC_IOCTL_CLEAR, 0)
            return True
        except (ImportError, OSError):
            return False

    def _close(self) -> None:
        self._stop.set()
        try:
            os.close(self._fd)
        except OSError:
            pass
        self._reader.join(timeout=1.0)

    def __repr__(self) -> str:
        return f"UsbtmcTransport({self.node})"


__all__ = ["UsbtmcTransport"]
