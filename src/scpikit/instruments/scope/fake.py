"""假示波器:没有真机也能把整条链路跑通、跑进 CI。

它模拟的是一台 RIGOL MHO954 的**指令行为**,而不是波形仿真器:
按 10 格时基窗口与存储深度算出采样率,按 8 格垂直窗口生成编码,
然后把 ``:WAVeform:DATA?`` 回成真正的 IEEE 488.2 块。

有了它,驱动的正确性(剥离块头、解码 16 bit、回读校验、触发轮询、
分块读取)可以在没有硬件、没有网络的时候被完整验证。
"""

from __future__ import annotations

import math
import struct
import time

from ...errors import TransportError
from ...transport.base import BaseTransport

from .mho954 import MEMORY_DEPTHS

_FULL_SCALE_DIVS = 8.0   # 垂直方向 8 格
_TIME_DIVS = 10.0        # 水平方向 10 格
_SCREEN_POINTS = 1000    # NORMal 模式下的屏幕点数

_RUN_COMMANDS = {"RUN", "STOP", "SINGLE", "SING"}


class FakeRigolTransport(BaseTransport):
    """一台 RIGOL MHO954 的软件替身。"""

    def __init__(
        self,
        *,
        idn: str = "RIGOL TECHNOLOGIES,MHO954,MHO9B000000000,00.01.00",
        memory_depth: int = 100_000,
        timebase_scale: float = 1e-3,
        channel_scale: float = 0.5,
        signal_freq: float = 1_000.0,
        amplitude_v: float = 0.2,
        offset_v: float = 0.0,
        channel_amplitudes: dict[int, float] | None = None,
        trigger_polls: int = 2,
        auto_sweep: bool = False,
        honor_scale: bool = True,
        honor_memory_depth: bool = True,
        # 以下四项的默认值都照抄真机实测行为。曾经默认成"更规整"的形式,
        # 结果驱动只在真机上翻车 —— 假仪器该模仿真机,包括它的怪脾气。
        numeric_format: bool = True,      # 真机格式回读是数字 1(=WORD)
        numeric_display: bool = True,      # 真机 DISPlay 回 1/0,不是 ON/OFF
        normal_points_zero: bool = True,   # 真机 NORMal 模式前导码 points 报 0
        respond: bool = True,
    ) -> None:
        super().__init__()
        self.idn = idn
        self._respond = respond
        self._auto_sweep = auto_sweep
        self._honor_scale = honor_scale
        self._honor_memdepth = honor_memory_depth
        self._numeric_format = numeric_format
        self._numeric_display = numeric_display
        self._normal_points_zero = normal_points_zero
        self._has_data = True
        # 真实 ADC 每帧都有 LSB 噪声。假仪器若每帧返回逐位相同的数据,
        # 驱动的"新鲜度校验"就无法通过 —— 而这正是真机暴露出来的行为差异。
        self._frame_noise = 0

        self.channels: dict[int, dict[str, object]] = {
            n: {"scale": channel_scale, "offset": 0.0, "coupling": "DC",
                "probe": 1.0, "bwlimit": "OFF", "display": "ON"}
            for n in (1, 2, 3, 4)
        }
        self.timebase = {"scale": timebase_scale, "offset": 0.0, "mode": "MAIN"}
        self.acquire = {"type": "NORMal", "mdepth": memory_depth}
        self.wave = {"source": 1, "format": "WORD", "mode": "NORMal",
                     "start": 1, "stop": _SCREEN_POINTS}
        self.trigger = {"status": "WAIT", "sweep": "SINGle", "edge_source": 1}
        self.signal = {
            "freq": signal_freq,
            "amplitude": amplitude_v,
            "offset": offset_v,
            "amplitudes": dict(channel_amplitudes or {}),
            "channels": {1, 2},
        }

        self._trigger_polls_needed = trigger_polls
        self._trigger_poll_count = 0
        # 错误队列是 FIFO,每次 :SYSTem:ERRor? 只取出一条(与真机一致)
        self.error_queue: list[str] = []

        self.commands: list[str] = []   # 收到的每一条指令(便于断言)
        self._pending = bytearray()

    # ---------------------------------------------------------------- 通道钩子
    def _send(self, data: bytes) -> None:
        command = data.decode("ascii", "replace").strip()
        if not command:
            return
        self.commands.append(command)
        if not self._respond:
            return
        # 链式指令:按 ';' 拆开逐条执行,查询结果用 ';' 拼成一行(与真机一致)
        parts = [part.strip() for part in command.split(";") if part.strip()]
        texts: list[str] = []
        for part in parts:
            reply = self._dispatch(part)
            if isinstance(reply, bytes):      # 波形数据是二进制块,不参与拼接
                self._pending += reply
            elif reply.strip():
                texts.append(reply.strip())
        if texts:
            self._pending += (";".join(texts) + "\n").encode("ascii", "replace")

    def _recv(self, timeout: float) -> bytes:
        if self._pending:
            chunk = bytes(self._pending)
            self._pending.clear()
            return chunk
        # 无数据:像真机一样"等一会儿再超时"
        time.sleep(min(max(timeout, 0.0), 0.005))
        return b""

    def _close(self) -> None:
        self._pending.clear()

    # ---------------------------------------------------------------- 设备状态
    @property
    def active_channels(self) -> int:
        return sum(1 for c in self.channels.values() if c["display"] == "ON")

    def sample_rate(self) -> float:
        """由存储深度与 10 格时间窗口反推采样率(与真机一致的关系)。"""
        window = float(self.timebase["scale"]) * _TIME_DIVS
        return float(self.acquire["mdepth"]) / window

    def available_points(self) -> int:
        if str(self.wave["mode"]).upper().startswith("RAW"):
            return int(self.acquire["mdepth"])
        return min(_SCREEN_POINTS, int(self.acquire["mdepth"]))

    def _x_increment(self) -> float:
        return 1.0 / self.sample_rate()

    def _x_origin(self) -> float:
        return -(_TIME_DIVS / 2.0) * float(self.timebase["scale"]) + float(self.timebase["offset"])

    def _y_scale(self, channel: int) -> tuple[float, float, float]:
        """返回 (y_increment, y_origin, y_reference)。"""
        fmt = str(self.wave["format"]).upper()
        probe = float(self.channels[channel]["probe"])
        scale = float(self.channels[channel]["scale"]) * probe
        offset = float(self.channels[channel]["offset"])
        if fmt.startswith("WORD"):
            y_inc = (_FULL_SCALE_DIVS * scale) / 65536.0
            y_ref = 32768.0
        else:
            y_inc = (_FULL_SCALE_DIVS * scale) / 256.0
            y_ref = 128.0
        return y_inc, -offset, y_ref

    def _volts(self, channel: int, index: int) -> float:
        t = self._x_origin() + index * self._x_increment()
        sig = self.signal
        if channel not in sig["channels"]:
            return float(self.channels[channel]["offset"])
        amplitudes = sig.get("amplitudes") or {}
        amplitude = float(amplitudes.get(channel, sig["amplitude"]))
        return float(sig["offset"]) + amplitude * math.sin(
            2.0 * math.pi * float(sig["freq"]) * t
        )

    def _waveform_bytes(self, start: int, stop: int) -> bytes:
        channel = int(self.wave["source"])
        fmt = str(self.wave["format"]).upper()
        y_inc, y_org, y_ref = self._y_scale(channel)

        self._frame_noise += 1
        codes: list[int] = []
        for i in range(start - 1, stop):
            raw = (self._volts(channel, i) - y_org) / y_inc + y_ref
            # 每帧加一点确定性抖动:让"两帧完全相同"只可能来自旧缓冲
            raw += ((i * 7 + self._frame_noise * 13) % 5) - 2
            if fmt.startswith("WORD"):
                codes.append(max(0, min(65535, int(round(raw)))))
            else:
                codes.append(max(0, min(255, int(round(raw)))))

        if fmt.startswith("WORD"):
            body = struct.pack(f"<{len(codes)}H", *codes)
        elif fmt.startswith("BYTE"):
            body = bytes(codes)
        else:  # ASCii
            return (",".join(f"{c:.6e}" for c in codes) + "\n").encode()

        head = f"#{len(str(len(body)))}{len(body)}".encode()
        return head + body

    # ---------------------------------------------------------------- 指令派发
    def _dispatch(self, command: str) -> str | bytes:
        raw = command.strip()
        is_query = raw.endswith("?")

        arg = ""
        head = raw.rstrip("?")
        if not is_query and " " in head:
            head, _, arg = head.partition(" ")
        arg = arg.strip()
        tokens = [t for t in head.upper().split(":") if t]
        if not tokens:
            return ""

        top = tokens[0]

        # ---- IEEE 488.2 公共指令
        if top == "*IDN":
            return self.idn + "\n"
        if top == "*RST":
            return ""

        # ---- 系统
        if top.startswith("SYST") and len(tokens) > 1 and tokens[1].startswith("ERR"):
            if self.error_queue:
                return self.error_queue.pop(0) + "\n"
            return '0,"No error"\n'

        # ---- 通道
        if top.startswith("CHAN") and len(tokens) > 1:
            channel = int(top.replace("CHANNEL", "").replace("CHAN", ""))
            field = tokens[1]
            key = self._channel_key(field)
            if key is None:
                return "" if not is_query else "\n"
            if is_query:
                value = self.channels[channel][key]
                if key == "display" and self._numeric_display:
                    return f"{'1' if str(value).upper() == 'ON' else '0'}\n"
                return f"{value:.6e}\n" if isinstance(value, float) else f"{value}\n"
            self._apply_channel(channel, key, arg)
            return ""

        # ---- 时基
        if top.startswith("TIM") and len(tokens) > 1:
            field = tokens[-1]
            if field.startswith("SCAL"):
                if is_query:
                    return f"{float(self.timebase['scale']):.6e}\n"
                self.timebase["scale"] = float(arg)
                return ""
            if field.startswith("OFFS"):
                if is_query:
                    return f"{float(self.timebase['offset']):.6e}\n"
                self.timebase["offset"] = float(arg)
                return ""
            if field.startswith("MODE"):
                if is_query:
                    return f"{self.timebase['mode']}\n"
                self.timebase["mode"] = arg.upper()
                return ""
            return ""

        # ---- 采集
        if top.startswith("ACQ") and len(tokens) > 1:
            field = tokens[-1]
            if field.startswith("MDEP"):
                if is_query:
                    return f"{self.acquire['mdepth']}\n"
                if self._honor_memdepth:
                    wanted = _parse_depth(arg)
                    # 真机行为:向下钳位到最近的合法档位,并往错误队列塞一条 -222。
                    # 注意这里**刻意不用** snap_memory_depth —— 那是驱动侧的向上吸附,
                    # 与仪器行为相反;假仪器要模仿的是仪器。
                    legal = [d for d in MEMORY_DEPTHS if d <= wanted]
                    clamped = legal[-1] if legal else MEMORY_DEPTHS[0]
                    if clamped != wanted:
                        self.error_queue.append('-222,"Data out of range"')
                    self.acquire["mdepth"] = clamped
                return ""
            if field.startswith("SRAT"):
                return f"{self.sample_rate():.6e}\n"
            if field.startswith("TYPE"):
                if is_query:
                    return f"{self.acquire['type']}\n"
                self.acquire["type"] = arg
                return ""
            return ""

        # ---- 运行控制
        if top in _RUN_COMMANDS:
            if top in ("SING", "SINGLE"):
                self.trigger["status"] = "WAIT"
                self._trigger_poll_count = 0
                # 真机行为:拿不到触发时会**清空缓冲**,之后点数变 0
                self._has_data = False
            elif top == "RUN":
                self.trigger["status"] = "RUN"
                self._has_data = True
            else:
                self.trigger["status"] = "STOP"
            return ""

        # ---- 触发
        if top.startswith("TRIG"):
            if len(tokens) > 1 and tokens[-1].startswith("FORC"):
                # 真机没有这条指令,报 -100
                self.error_queue.append('-100,"Command err"')
                return ""
            if len(tokens) > 1 and tokens[-1].startswith("STAT"):
                if self._auto_sweep:
                    return "AUTO\n"
                if self.trigger["status"] == "WAIT":
                    self._trigger_poll_count += 1
                    if self._trigger_poll_count >= self._trigger_polls_needed:
                        self.trigger["status"] = "TD"
                        self._has_data = True      # 触发后才有新数据
                return f"{self.trigger['status']}\n"
            return ""

        # ---- 波形
        if top.startswith("WAV") and len(tokens) > 1:
            return self._wave_command(tokens[-1], arg, is_query)

        return ""

    @staticmethod
    def _channel_key(field: str) -> str | None:
        mapping = {
            "SCAL": "scale", "OFFS": "offset", "COUP": "coupling",
            "PROB": "probe", "BWL": "bwlimit", "DISP": "display",
        }
        for prefix, key in mapping.items():
            if field.startswith(prefix):
                return key
        return None

    def _apply_channel(self, channel: int, key: str, arg: str) -> None:
        if key == "scale":
            if self._honor_scale and arg:
                self.channels[channel]["scale"] = float(arg)
        elif key == "offset":
            if self._honor_scale and arg:
                self.channels[channel]["offset"] = float(arg)
        elif key == "probe":
            self.channels[channel]["probe"] = float(arg) if arg else 1.0
        elif key == "bwlimit":
            self.channels[channel]["bwlimit"] = arg.upper().replace("MHZ", "M")
        elif key == "coupling":
            self.channels[channel]["coupling"] = arg.upper()
        elif key == "display":
            self.channels[channel]["display"] = arg.upper()

    def _wave_command(self, field: str, arg: str, is_query: bool) -> str | bytes:
        if field.startswith("SOUR"):
            if is_query:
                return f"CHAN{self.wave['source']}\n"
            self.wave["source"] = int(
                arg.upper().replace("CHANNEL", "").replace("CHAN", "")
            )
            return ""
        if field.startswith("FORM"):
            if is_query:
                fmt = str(self.wave["format"]).upper()
                if self._numeric_format:
                    # 真机 :WAVeform:FORMat? 也回数字编码:1 = WORD
                    return f"{'1' if fmt.startswith('WORD') else '0'}\n"
                return f"{fmt}\n"
            self.wave["format"] = arg.upper()
            return ""
        if field.startswith("MODE"):
            if is_query:
                return f"{self.wave['mode']}\n"
            self.wave["mode"] = arg.upper()
            # 换模式后区间回到默认,免得上一轮的 RAW 区间污染本次读取
            self.wave["start"] = 1
            self.wave["stop"] = self.available_points()
            return ""
        if field.startswith("PREAM"):
            return self._preamble_text()
        if field.startswith("POIN"):
            return f"{self.available_points() if self._has_data else 0}\n" if is_query else ""
        if field.startswith("STAR"):
            if is_query:
                return f"{self.wave['start']}\n"
            self.wave["start"] = int(float(arg))
            return ""
        if field.startswith("STOP"):
            if is_query:
                return f"{self.wave['stop']}\n"
            self.wave["stop"] = int(float(arg))
            return ""
        if field.startswith("DATA"):
            if not self._has_data:
                return ""
            start = int(self.wave["start"])
            stop = min(int(self.wave["stop"]), self.available_points())
            if stop < start:
                raise TransportError(f"波形区间非法:start={start} stop={stop}")
            return self._waveform_bytes(start, stop)
        return ""

    def _preamble_text(self) -> str:
        channel = int(self.wave["source"])
        y_inc, y_org, y_ref = self._y_scale(channel)
        fmt = "WORD" if str(self.wave["format"]).upper().startswith("WORD") else "BYTE"
        if self._numeric_format:
            # 真机固件 00.01.00 回报数字编码:1 = WORD
            fmt = "1" if fmt == "WORD" else "0"
        normal = not str(self.wave["mode"]).upper().startswith("RAW")
        points_field = 0 if (normal and self._normal_points_zero) else self.available_points()
        fields: list[object] = [
            fmt,
            "NORM",
            points_field,
            1,
            self._x_increment(),
            self._x_origin(),
            0.0,
            y_inc,
            y_org,
            y_ref,
        ]
        parts = [
            v if isinstance(v, str) else ("0" if v == 0 else f"{v:.9e}") for v in fields
        ]
        return ",".join(parts) + "\n"

    # ---------------------------------------------------------------- 测试辅助
    def mark_triggered(self) -> None:
        self.trigger["status"] = "TD"

    def set_respond(self, value: bool) -> None:
        self._respond = value


def _parse_depth(token: str) -> int:
    """把 '10K' / '1M' / '100000' 之类的写法换算成点数。"""
    token = token.strip().upper()
    multiplier = 1
    if token.endswith("K"):
        multiplier, token = 1000, token[:-1]
    elif token.endswith("M"):
        multiplier, token = 1_000_000, token[:-1]
    return int(float(token) * multiplier)
