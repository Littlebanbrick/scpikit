"""仪器通用抽象。

这里放"任何一台 SCPI 仪器都长得出来"的东西:身份信息与最小接口。
信号发生器、程控电源的驱动将来都从 :class:`Instrument` 派生。
"""

from __future__ import annotations

import abc
from dataclasses import dataclass


@dataclass(frozen=True)
class Identity:
    vendor: str
    model: str
    serial: str
    firmware: str
    raw: str

    @classmethod
    def parse(cls, text: str) -> "Identity":
        parts = [p.strip() for p in text.split(",")]
        while len(parts) < 4:
            parts.append("")
        return cls(parts[0], parts[1], parts[2], parts[3], text)


class Instrument(abc.ABC):
    """一台可远程程控的仪器的最小契约。

    刻意保持极窄:只承诺"能报身份""能报状态快照""能查错误队列"。
    采集、设电压、切档位这些差异太大,留给各自的驱动。
    """

    @abc.abstractmethod
    def identify(self) -> Identity:
        """读回 ``*IDN?`` 并解析。"""

    @abc.abstractmethod
    def snapshot(self) -> dict[str, object]:
        """当前状态快照 —— 每个 trial 都要存一份,否则"可复现"是空话。"""

    @abc.abstractmethod
    def check_errors(self) -> str:
        """读仪器错误队列。空队列应为 ``'0,"No error"'``。"""
