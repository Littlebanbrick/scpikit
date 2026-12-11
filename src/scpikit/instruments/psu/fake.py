"""假 DP2031:按真机回读格式构造应答,用于无硬件开发与回归。

照抄的细节(都来自实测,不是照手册写的):

  * ``:APPLy? CHn`` 回 ``CHn:32V/3A,0.500,0.1000`` —— **额定值写在回读里**;
  * ``:OUTPut:STATe?`` 回 ``0`` / ``1``,不是 ``ON`` / ``OFF``;
  * ``*OPC?`` 回 ``+1``(带正号);
  * 超范围报 ``-222,"Data out of range"``,**不静默钳位**;
  * ``:VOLTage CHn,x`` 这种写法无效,报 ``-109,"Missing parameter"``。
"""

from __future__ import annotations

import time

from ...errors import TransportError
from ...transport.base import BaseTransport

RATINGS = {1: (32.0, 3.0), 2: (32.0, 3.0), 3: (6.0, 5.0)}
_CURRENT_DECIMALS = {1: 4, 2: 4, 3: 3}


class FakeDp2031(BaseTransport):
    """一台 RIGOL DP2031 的软件替身。"""

    def __init__(
        self,
        *,
        idn: str = "Rigol Technologies,DP2031,DP000000000000,00.01.02.00.07",
        honor_setpoint: bool = True,
    ) -> None:
        super().__init__()
        self.idn = idn
        self._honor_setpoint = honor_setpoint
        self.channels = {
            ch: {"voltage": 0.0, "current": 0.1, "on": False,
                 "ovp": RATINGS[ch][0] * 1.1, "ocp": RATINGS[ch][1] * 1.1}
            for ch in (1, 2, 3)
        }
        self.error_queue: list[str] = []
        self.commands: list[str] = []
        self._pending = bytearray()

    # ---------------------------------------------------------------- 钩子
    def _send(self, data: bytes) -> None:
        command = data.decode("ascii", "replace").strip()
        if not command:
            return
        self.commands.append(command)
        self._pending += self._dispatch(command).encode("ascii", "replace")

    def _recv(self, timeout: float) -> bytes:
        if self._pending:
            chunk = bytes(self._pending)
            self._pending.clear()
            return chunk
        time.sleep(min(max(timeout, 0.0), 0.005))
        return b""

    def _close(self) -> None:
        self._pending.clear()

    # ---------------------------------------------------------------- 派发
    def _dispatch(self, command: str) -> str:
        upper = command.upper()

        if upper == "*IDN?":
            return self.idn + "\n"
        if upper == "*OPC?":
            return "+1\n"
        if upper.startswith(":SYST") and "ERR" in upper:
            return (self.error_queue.pop(0) if self.error_queue else '0,"No error"') + "\n"

        channel = _channel_of(upper)
        if channel is None:
            self.error_queue.append('-113,"Undefined header"')
            raise TransportError(f"未知指令或通道:{command}")

        state = self.channels[channel]
        rating_v, rating_a = RATINGS[channel]

        if upper.startswith(":APPLY?"):
            return (
                f"CH{channel}:{rating_v:g}V/{rating_a:g}A,"
                f"{state['voltage']:.3f},{state['current']:.{_CURRENT_DECIMALS[channel]}f}\n"
            )
        if upper.startswith(":APPLY "):
            return self._apply(channel, command)
        if upper.startswith(":OUTPUT:STAT"):
            # 查询形如 ``:OUTPut:STATe? CH1`` —— 结尾是通道号而不是问号
            if "?" in upper:
                return f"{1 if state['on'] else 0}\n"
            return ""
        if upper.startswith(":OUTPUT:OVP:VALUE"):
            return self._protection(channel, "ovp", command)
        if upper.startswith(":OUTPUT:OCP:VALUE"):
            return self._protection(channel, "ocp", command)
        if upper.startswith(":OUTPUT "):
            tail = command.split(None, 1)[1].strip().upper()
            state["on"] = tail.endswith("ON")
            return ""
        if upper.startswith(":VOLTAGE") or upper.startswith(":CURRENT"):
            # 真机对这两种写法报 -109,而不是 -113
            self.error_queue.append('-109,"Missing parameter"')
            return ""
        if upper.startswith(":MEASURE:VOLT"):
            return f"{(state['voltage'] if state['on'] else 0.0):.4f}\n"
        if upper.startswith(":MEASURE:CURR"):
            return f"0.000000\n"
        if upper.startswith(":MEASURE:POWER"):
            return f"0.000\n"

        self.error_queue.append('-113,"Undefined header"')
        raise TransportError(f"未实现:{command}")

    def _apply(self, channel: int, command: str) -> str:
        args = [part.strip() for part in command.split(None, 1)[1].split(",")]
        rating_v, rating_a = RATINGS[channel]
        try:
            voltage = float(args[1]) if len(args) > 1 else None
            current = float(args[2]) if len(args) > 2 else None
        except (IndexError, ValueError):
            self.error_queue.append('-109,"Missing parameter"')
            return ""
        if voltage is not None and abs(voltage) > rating_v:
            self.error_queue.append('-222,"Data out of range"')
            return ""
        if current is not None and abs(current) > rating_a:
            self.error_queue.append('-222,"Data out of range"')
            return ""
        state = self.channels[channel]
        if not self._honor_setpoint:
            return ""
        if voltage is not None:
            state["voltage"] = voltage
        if current is not None:
            state["current"] = current
        return ""

    def _protection(self, channel: int, key: str, command: str) -> str:
        state = self.channels[channel]
        # 查询形如 ``:OUTPut:OVP:VALue? CH1`` —— 结尾是通道号,不是问号
        if "?" in command:
            return f"{state[key]:.3f}\n"
        value = command.split()[-1].split(",")[-1]
        try:
            state[key] = float(value)
        except ValueError:
            self.error_queue.append('-109,"Missing parameter"')
        return ""


def _channel_of(upper: str) -> int | None:
    for ch in (1, 2, 3):
        if upper.startswith(f":APPLY CH{ch}") or upper.endswith(f"CH{ch}") \
                or f"CH{ch}," in upper or f"CH{ch}?" in upper:
            return ch
    return None


__all__ = ["FakeDp2031", "RATINGS"]
