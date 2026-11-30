"""波形数据结构:与具体仪器型号无关。

示波器、将来的任意波形发生器,产出的都是"一串采样点 + 时间轴 + 量程换算系数",
所以这些结构放在通用层,而不是塞在某台仪器的驱动文件里。

顺带修掉一个分层倒挂:此前 ``features.py`` 和 ``store.py`` 都要
``from .instruments.rigol_mho import Waveform`` —— 通用层依赖具体仪器驱动。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .errors import TransportError

_WORD_MAX = 65535
_BYTE_MAX = 255


@dataclass(frozen=True)
class Preamble:
    """``:WAVeform:PREamble?`` 的十个字段。"""

    format: str
    type: str
    points: int
    count: int
    x_increment: float
    x_origin: float
    x_reference: float
    y_increment: float
    y_origin: float
    y_reference: float

    @classmethod
    def parse(cls, text: str) -> "Preamble":
        fields = [f.strip() for f in text.split(",")]
        if len(fields) < 10:
            raise TransportError(f"preamble 字段不足 10 个:{text!r}")
        return cls(
            format=fields[0],
            type=fields[1],
            points=int(float(fields[2])),
            count=int(float(fields[3])),
            x_increment=float(fields[4]),
            x_origin=float(fields[5]),
            x_reference=float(fields[6]),
            y_increment=float(fields[7]),
            y_origin=float(fields[8]),
            y_reference=float(fields[9]),
        )

    @property
    def sample_rate(self) -> float:
        return 1.0 / self.x_increment if self.x_increment else math.nan


@dataclass
class Waveform:
    """一条已解码的波形:时间轴与电压都直接可用。"""

    channel: int
    time: list[float]
    volts: list[float]
    preamble: Preamble
    codes: list[int] = field(default_factory=list, repr=False)

    @property
    def points(self) -> int:
        return len(self.volts)

    @property
    def sample_rate(self) -> float:
        return self.preamble.sample_rate

    @property
    def v_floor(self) -> float:
        """本档量程对应的最低可编码电压,用来判断是否削底。"""
        top = _WORD_MAX if self.preamble.format.upper().startswith("WORD") else _BYTE_MAX
        return (0 - self.preamble.y_origin - self.preamble.y_reference) * self.preamble.y_increment

    @property
    def v_ceiling(self) -> float:
        top = _WORD_MAX if self.preamble.format.upper().startswith("WORD") else _BYTE_MAX
        return (top - self.preamble.y_origin - self.preamble.y_reference) * self.preamble.y_increment

    def stats(self) -> dict[str, float]:
        n = self.points
        if n == 0:
            return {}
        total = sum(self.volts)
        mean = total / n
        var = sum((v - mean) ** 2 for v in self.volts) / n
        return {
            "points": n,
            "mean_v": mean,
            "min_v": min(self.volts),
            "max_v": max(self.volts),
            "pp_v": max(self.volts) - min(self.volts),
            "rms_v": math.sqrt(var),
            "v_floor": self.v_floor,
            "v_ceiling": self.v_ceiling,
        }
