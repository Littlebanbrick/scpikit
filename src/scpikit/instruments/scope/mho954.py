"""RIGOL MHO954 示波器驱动。

设计原则(每条都对应一个真实的坑):

1. **不问就不知道**。每次设置完都回读校验;不等就信,迟早拿到
   量程不对的整批数据。
2. **禁用 AUToscale**。自动量程在不同 trial 之间会选不同的垂直档,
   8~12 bit 的量化误差随之变化,实验之间就不可比了。
3. **时基/采样率显式设定**。500 MHz / 4 GSa/s 对本项目是严重过剩:
   默认 10 kpts 在 4 GSa/s 下只有 2.5 µs 窗口,连一个 kHz 周期的百分之一
   都不到。必须主动压到 1~50 MSa/s。
4. **12 bit 按 WORD(16 bit)读**。用 BYTE 会白白丢掉 4 bit 分辨率。
5. **触发失败/削顶必须报无效**,不能静默返回数据。
6. **时间轴回读**,不硬编码采样间隔。
"""

from __future__ import annotations

import struct
import time

from ...errors import InstrumentError, InvalidMeasurement, SettingMismatch, TransportError
from ...transport.base import BaseTransport, DEFAULT_TIMEOUT
from ...waveform import Preamble, Waveform
from ..base import Identity, Instrument

DEFAULT_CHUNK_POINTS = 100_000

# 存储深度**不是任意值**,只能从这批档位里取(实测 1k~100M 全部精确生效)。
# 给了不在表里的值(例如 20000),仪器会静默改成最近的合法值并报 -222,"Data out of range"。
MEMORY_DEPTHS: tuple[int, ...] = (
    1_000,
    10_000,
    100_000,
    1_000_000,
    10_000_000,
    25_000_000,
    50_000_000,
    100_000_000,
)


def snap_memory_depth(requested: int) -> int:
    """把请求的存储深度吸附到合法的、**不小于**请求值的最近档位。

    仪器只接受 ``MEMORY_DEPTHS`` 里的档位:给 20000 这种值,它会**向下**改成
    10000 并往错误队列塞一条 ``-222,"Data out of range"``。

    这里刻意**与仪器相反,向上吸附**(20000 → 100000):少采一点就是分辨率损失、
    会直接进测量误差;多采一点只是传输慢些。这个差异是故意的,改动前先想清楚。
    """
    for depth in MEMORY_DEPTHS:
        if depth >= requested:
            return depth
    return MEMORY_DEPTHS[-1]


def _frame_signature(codes: list[int]) -> int:
    """给一帧数据算个整数指纹。同一帧重复读会给出相同指纹。"""
    if not codes:
        return 0
    # 采样前 64 个码 + 全部码的和,足以区分,且比整体哈希便宜
    return hash((tuple(codes[:64]), sum(codes) & 0xFFFFFFFF, len(codes)))


def _as_float(raw: str, command: str) -> float:
    """把回读文本转成数值。解析失败时给出能定位问题的信息。

    裸 ``ValueError`` 毫无用处 —— 它不告诉你是哪条指令、回了什么。
    最常见的原因是**应答错位**(拿到上一条指令的答案),所以提示里点名这一条。
    """
    try:
        return float(raw)
    except ValueError as exc:
        raise InstrumentError(
            f"{command} 的回读不是数值:{raw!r}。"
            "若回的是另一条指令的答案,说明传输层应答错位,"
            "检查链式查询的值个数是否与请求一致。"
        ) from exc


def _on_off(value: object) -> str:
    """把开关类回读统一成 ``"ON"`` / ``"OFF"``。

    不同固件回报形式不一致(``ON`` / ``1`` / ``TRUE``)。设置开关时若把 ``"1"``
    误判成关,通道会被静默关掉 —— 不抛异常,只在下一次测量时表现为"没有数据"。
    """
    text = str(value).strip().upper()
    return "ON" if text in ("1", "ON", "TRUE", "YES") else "OFF"


# --------------------------------------------------------------------- 驱动
class RigolMHO(Instrument):
    """RIGOL MHO 系列(本项目为 MHO954)驱动。"""

    def __init__(
        self,
        transport: BaseTransport,
        *,
        strict: bool = True,
        readback_tolerance: float = 0.02,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.t = transport
        self.strict = strict
        self.readback_tolerance = readback_tolerance
        self.timeout = timeout
        self._identity: Identity | None = None
        self._last_preamble_text: str = ""
        # 每通道上一帧的指纹,用来判断新采集是否真的换了数据
        self._last_frame: dict[int, int] = {}

    # ------------------------------------------------------------- 基础
    def identify(self) -> Identity:
        raw = self.t.query("*IDN?", timeout=self.timeout)
        self._identity = Identity.parse(raw)
        return self._identity

    @property
    def identity(self) -> Identity:
        if self._identity is None:
            return self.identify()
        return self._identity

    def check_errors(self) -> str:
        """读**一条**仪器错误。空队列返回 ``'0,"No error"'``。

        注意队列是 FIFO,每次只取出一条。想确认"当前是否干净",用 :meth:`drain_errors`。
        """
        return self.t.query(":SYSTem:ERRor?", timeout=self.timeout)

    def drain_errors(self, limit: int = 200) -> list[str]:
        """清空错误队列,返回所有历史错误。

        必须这样做才能判断"当前有没有出错":队列是 FIFO 且每条查询只取一条,
        若只读一次,一条几周前留下的错误会让之后每一次检查都像"刚刚出错"。
        实测就遇到过队列里积了 17 条 ``-200``,导致命令行工具一启动就误报。
        """
        errors: list[str] = []
        for _ in range(limit):
            reply = self.check_errors().strip()
            if reply.startswith("0,") or not reply:
                return errors
            errors.append(reply)
        errors.append(f"(错误条数超过 {limit},可能仍在持续产生错误)")
        return errors

    # ------------------------------------------------------------- 通道
    def set_channel(
        self,
        channel: int,
        *,
        scale: float | None = None,
        offset: float | None = None,
        coupling: str | None = None,
        probe: float | None = None,
        bwlimit: str | None = None,
        display: bool | None = None,
        verify: bool = True,
    ) -> None:
        """设置模拟通道。``scale`` 单位为 V/div,``offset`` 单位为 V。

        所有设置合成**一条**消息发送,回读校验也合成**一次**链式查询。
        实测该型号支持链式设置与链式查询(应答为一行、分号隔开)。
        """
        self._check_channel(channel)
        commands: list[str] = []
        checks: list[tuple[str, float, str, float | None]] = []

        if display is not None:
            commands.append(f":CHANnel{channel}:DISPlay {'ON' if display else 'OFF'}")
        if coupling is not None:
            commands.append(f":CHANnel{channel}:COUPling {coupling.upper()}")
        if probe is not None:
            commands.append(f":CHANnel{channel}:PROBe {probe:g}")
        if bwlimit is not None:
            # 20M 带宽限制:测噪声时打开,避免把示波器自己的噪声算进去
            commands.append(f":CHANnel{channel}:BWLimit {bwlimit.upper()}")
        if scale is not None:
            commands.append(f":CHANnel{channel}:SCALe {scale:.6e}")
            checks.append((f":CHANnel{channel}:SCALe?", scale, f"CH{channel} 垂直档位", None))
        if offset is not None:
            commands.append(f":CHANnel{channel}:OFFSet {offset:.6e}")
            checks.append(
                (f":CHANnel{channel}:OFFSet?", offset, f"CH{channel} 垂直偏移", 1e-3)
            )

        if not commands:
            return
        self.t.write_many(commands)

        if verify and checks:
            values = self.t.query_many([item[0] for item in checks])
            for (command, expected, what, absolute_tol), actual in zip(checks, values):
                self._verify(
                    _as_float(actual, command), expected, what, absolute_tol=absolute_tol
                )

    def _query_float(self, command: str) -> float:
        return _as_float(self.t.query(command, timeout=self.timeout), command)

    def get_channel(self, channel: int) -> dict[str, object]:
        """一次链式查询读回六项(原先要 6 次往返)。"""
        self._check_channel(channel)
        ch = channel
        names = ("scale", "offset", "coupling", "probe", "bwlimit", "display")
        values = self.t.query_many(
            [
                f":CHANnel{ch}:SCALe?",
                f":CHANnel{ch}:OFFSet?",
                f":CHANnel{ch}:COUPling?",
                f":CHANnel{ch}:PROBe?",
                f":CHANnel{ch}:BWLimit?",
                f":CHANnel{ch}:DISPlay?",
            ]
        )
        raw = dict(zip(names, values))
        return {
            "scale_v_per_div": _as_float(raw["scale"], f":CHANnel{ch}:SCALe?"),
            "offset_v": _as_float(raw["offset"], f":CHANnel{ch}:OFFSet?"),
            "coupling": raw["coupling"],
            "probe": _as_float(raw["probe"], f":CHANnel{ch}:PROBe?"),
            "bwlimit": raw["bwlimit"],
            "display": _on_off(raw["display"]),
        }

    # ------------------------------------------------------------- 时基
    def set_timebase(
        self, scale: float, *, offset: float | None = None, verify: bool = True
    ) -> None:
        """``scale`` 单位为 s/div。屏幕上共 10 格。"""
        self.t.write(":TIMebase:MODE MAIN")
        self.t.write(f":TIMebase:MAIN:SCALe {scale:.6e}")
        if offset is not None:
            self.t.write(f":TIMebase:MAIN:OFFSet {offset:.6e}")
        if verify:
            self._verify(
                float(self.t.query(":TIMebase:MAIN:SCALe?", timeout=self.timeout)),
                scale, "时基档位",
            )

    def get_sample_rate(self) -> float:
        return float(self.t.query(":ACQuire:SRATe?", timeout=self.timeout))

    # ------------------------------------------------------------- 采集
    def set_acquire(
        self,
        *,
        memory_depth: int | None = None,
        acquire_type: str | None = None,
        verify: bool = True,
    ) -> None:
        if acquire_type is not None:
            self.t.write(f":ACQuire:TYPE {acquire_type.upper()}")
        if memory_depth is not None:
            self.t.write(f":ACQuire:MDEPth {snap_memory_depth(int(memory_depth))}")
        if verify and memory_depth is not None:
            expected = snap_memory_depth(int(memory_depth))
            actual = int(float(self.t.query(":ACQuire:MDEPth?", timeout=self.timeout)))
            if actual != expected:
                raise SettingMismatch(
                    f"存储深度未生效:设定 {memory_depth}(吸附为 {expected}),回读 {actual}。"
                    f"合法档位只有 {list(MEMORY_DEPTHS)}。"
                )

    def configure_for_measurement(
        self,
        *,
        channels: tuple[int, ...] = (1, 2),
        vertical_scale: float,
        timebase_scale: float,
        memory_depth: int,
        coupling: str = "DC",
        probe: float = 1.0,
        bwlimit: str | None = None,
    ) -> dict[str, object]:
        """把台架一次性调到已知、可复现的测量状态。

        全部设置压成**一条**消息发送,关键项用**一次**链式查询回读校验。
        先发 ``:STOP``:让随后的一次单次采集从确定的停止态开始。
        (曾以为运行中改档位会触发 ``-200``,实测证伪 —— 那是错误队列里
        历史遗留的陈旧条目,与改档位无关。详见 ``docs/排错.md``。)
        """
        commands: list[str] = [":STOP"]
        for ch in (1, 2, 3, 4):
            commands.append(f":CHANnel{ch}:DISPlay {'ON' if ch in channels else 'OFF'}")
        commands.append(":TIMebase:MODE MAIN")
        snapped_depth = snap_memory_depth(int(memory_depth))
        commands.append(f":ACQuire:MDEPth {snapped_depth}")
        commands.append(f":TIMebase:MAIN:SCALe {timebase_scale:.6e}")
        for ch in channels:
            commands.extend(
                [
                    f":CHANnel{ch}:SCALe {vertical_scale:.6e}",
                    f":CHANnel{ch}:OFFSet 0.000000e+00",
                    f":CHANnel{ch}:COUPling {coupling.upper()}",
                    f":CHANnel{ch}:PROBe {probe:g}",
                ]
            )
            if bwlimit is not None:
                commands.append(f":CHANnel{ch}:BWLimit {bwlimit.upper()}")
        self.t.write_many(commands)

        # 关键项一次回读校验:档位与存储深度错了,整批数据都不可比
        check_cmds = [":ACQuire:MDEPth?", ":TIMebase:MAIN:SCALe?"]
        for ch in channels:
            check_cmds.append(f":CHANnel{ch}:SCALe?")
        values = self.t.query_many(check_cmds)
        actual_depth = int(float(values[0]))
        if actual_depth != snapped_depth:
            raise SettingMismatch(
                f"存储深度未生效:设定 {memory_depth}(吸附为 {snapped_depth}),"
                f"回读 {actual_depth}。合法档位只有 {list(MEMORY_DEPTHS)}。"
            )
        self._verify(_as_float(values[1], ":TIMebase:MAIN:SCALe?"), timebase_scale, "时基档位")
        for ch, value in zip(channels, values[2:]):
            self._verify(
                _as_float(value, f":CHANnel{ch}:SCALe?"),
                vertical_scale,
                f"CH{ch} 垂直档位",
            )
        return self.snapshot(channels=channels)

    def snapshot(self, *, channels: tuple[int, ...] = (1, 2)) -> dict[str, object]:
        """仪器状态快照 —— 每个 trial 都要存一份,否则"可复现"是空话。"""
        ident = self.identity
        snap: dict[str, object] = {
            "idn": ident.raw,
            "model": ident.model,
            "serial": ident.serial,
            "firmware": ident.firmware,
            "timebase_s_per_div": float(self.t.query(":TIMebase:MAIN:SCALe?", timeout=self.timeout)),
            "memory_depth": int(float(self.t.query(":ACQuire:MDEPth?", timeout=self.timeout))),
            "sample_rate_hz": self.get_sample_rate(),
            "channels": {},
        }
        for ch in channels:
            snap["channels"][str(ch)] = self.get_channel(ch)
        return snap

    # ------------------------------------------------------------- 触发
    def acquire_screen(
        self, channel: int = 1, dwells: tuple[float, ...] = (0.1, 0.3, 0.6, 1.2)
    ) -> Waveform:
        """**不依赖触发**地采一屏数据:反复 ``:RUN`` → ``:STOP`` 直到拿到非空波形。

        实测这台仪器的行为(见 ``scripts/acquire_probe.py``):

        * ``:RUN`` → ``:STOP`` **可用**,不需要信号跨过触发电平;
        * ``:TRIGger:FORCe`` **不存在**(报 ``-100,"Command err"``);
        * ``:SINGle`` 在拿不到触发时会**清空缓冲** —— 之后点数变 0,
          看起来像"仪器坏了",其实是上一次采集被丢弃了。

        所以凡是"测未知信号"的场合都必须走这条路,而不是 ``:SINGle``。
        等待时间逐次加长:改过档位/时基之后,第一次往往还没采到就 STOP 了。

        首次等待取 0.1 s 而不是更长:一次采集本身只有几十毫秒(1 ms/div、10k 点),
        多等纯属浪费 —— 实测把它从 0.3 s 降到 0.1 s 能省下约 0.2 s/trial。
        """
        self.t.write(":TRIGger:SWEep AUTO")
        last = ""
        for dwell in dwells:
            self.t.write(":RUN")
            time.sleep(dwell)
            self.t.write(":STOP")
            time.sleep(0.05)
            try:
                wave = self.read_waveform(channel)
            except (InvalidMeasurement, TransportError) as exc:
                last = str(exc)
                continue
            if wave.points == 0:
                last = "读回 0 点"
                continue
            # **必须证明这一帧是新的。** 只判断"点数 > 0"是不够的:
            # 旧缓冲同样点数 > 0,于是陈旧数据会被当成新采集返回。
            # 实测踩过 —— 通道上什么都没接,却连续 6 次读到同一个 500 mV 的旧帧,
            # 而当时所有判据都显示"正常"。
            signature = _frame_signature(wave.codes)
            baseline = self._last_frame.get(channel)
            if baseline is None:
                # **首次读取没有对照基线**:缓冲区里可能躺着上一轮的旧帧
                # (实测:连接后第一次读,拿到了上一个会话留下的 500 mV)。
                # 先记下这一帧、再采一次,那次才有比较对象。
                self._last_frame[channel] = signature
                last = "首次读取,无对照基线,重采一次"
                continue
            if signature == baseline:
                last = "读到与上一帧完全相同的数据(示波器没有产生新采集)"
                continue
            self._last_frame[channel] = signature
            return wave
        raise InvalidMeasurement(
            f"CH{channel} 连续 {len(dwells)} 次都没有拿到新数据(最后一次:{last})。"
            "可能是示波器停在 STOP 且 :RUN 未生效、或前面板处于冻结状态。"
        )

    def auto_trigger_level(self, channel: int = 1, dwell: float = 0.2) -> dict[str, float]:
        """先自由采集看一眼波形,再把触发电平设到高低电平的中点。

        **不要凭猜测设触发电平。** 实测踩过:探头补偿方波是 0 → 3 V 的方波,
        把触发电平设成 0 V 正好压在底边上,信号永远跨不过去,状态一直是 ``WAIT``,
        看起来像"探头没信号",其实是触发电平选错了。

        做法:切到 AUTO 扫描自由采样,读一屏波形,取 (min+max)/2 作为电平。
        """
        del dwell  # 保留参数兼容旧调用;实际等待由 acquire_screen 的逐次加长策略决定
        wave = self.acquire_screen(channel)
        low = min(wave.volts)
        high = max(wave.volts)
        mid = (low + high) / 2.0
        self.t.write(f":TRIGger:EDGE:SOURce CHANnel{channel}")
        self.t.write(f":TRIGger:EDGE:LEVel {mid:.6e}")
        return {"low_v": low, "high_v": high, "mid_v": mid, "amplitude_v": high - low}

    def auto_trigger_level_at(self, channel: int, reference: float) -> float:
        """把触发电平设到已知参考电平(例如中值)。"""
        self.t.write(f":TRIGger:EDGE:SOURce CHANnel{channel}")
        self.t.write(f":TRIGger:EDGE:LEVel {reference:.6e}")
        return reference

    def single_capture(
        self,
        *,
        timeout: float = 5.0,
        poll_interval: float = 0.02,
        edge_source: int | None = None,
        edge_level: float | None = None,
    ) -> None:
        """单次采集并等到触发完成。

        **必须轮询 ``:TRIGger:STATus?``**。发完 ``:SINGle`` 立刻读波形,
        读到的是上一轮的旧数据 —— 而且看起来完全正常,是最难发现的错。
        """
        if edge_source is not None:
            self.t.write(f":TRIGger:EDGE:SOURce CHANnel{edge_source}")
            if edge_level is not None:
                self.t.write(f":TRIGger:EDGE:LEVel {edge_level:.6e}")
        self.t.write(":TRIGger:SWEep SINGle")
        self.t.write(":SINGle")

        deadline = time.monotonic() + timeout
        status = ""
        while time.monotonic() < deadline:
            status = self.t.query(":TRIGger:STATus?", timeout=self.timeout).strip().upper()
            if status in ("TD", "STOP"):
                self.t.write(":STOP")
                return
            if status == "AUTO":
                raise InvalidMeasurement(
                    "触发条件迟迟不满足,仪器已转入 AUTO 扫描 —— "
                    "通常是信号幅度太小或未接入,这次数据不可信"
                )
            time.sleep(poll_interval)
        raise InvalidMeasurement(
            f"等待触发超时({timeout:.1f}s),最后状态 {status!r} —— 本次采集无效"
        )

    # ------------------------------------------------------------- 读波形
    def read_preamble(self) -> Preamble:
        self._last_preamble_text = self.t.query(":WAVeform:PREamble?", timeout=self.timeout)
        return Preamble.parse(self._last_preamble_text)

    def read_waveform(
        self,
        channel: int = 1,
        *,
        raw: bool = False,
        chunk_points: int = DEFAULT_CHUNK_POINTS,
        timeout: float = 30.0,
    ) -> Waveform:
        """读取一条波形。

        ``raw=False`` 读屏幕数据(约 1 kpts,快,适合调试);
        ``raw=True`` 读全部存储深度,按 ``chunk_points`` 分块传输。

        **不依赖前导码里的点数。** 实测该固件在 ``NORMal`` 模式下把 ``points``
        报成 **0**(而存储深度是正常的 10000),照它去算会直接判"没有数据"。
        屏上数据就发一次 ``:WAVeform:DATA?`` 读回多少算多少;RAW 模式若点数不可信,
        改用 ``:ACQuire:MDEPth?`` 作为长度。
        """
        self._check_channel(channel)
        self.t.write(f":WAVeform:SOURce CHANnel{channel}")
        self.t.write(":WAVeform:FORMat WORD")   # 12 bit 仪器不能用 BYTE
        # 回读校验:格式没生效的话,后面会把二进制当文本解析,得到一堆乱码。
        # 注意 MHO954 固件 00.01.00 回报的是数字编码(1 = WORD),不是字母。
        fmt = self.t.query(":WAVeform:FORMat?", timeout=self.timeout).strip().upper()
        if not (fmt.startswith("WORD") or fmt == "1"):
            err = self.t.query(":SYSTem:ERRor?", timeout=self.timeout)
            raise SettingMismatch(
                f"波形格式未生效:期望 WORD(12 bit),回读 {fmt!r}。仪器错误队列:{err}"
            )
        self.t.write(f":WAVeform:MODE {'RAW' if raw else 'NORMal'}")

        preamble = self.read_preamble()

        if not raw:
            body = self.t.query_block(":WAVeform:DATA?", timeout=timeout)
            if not body:
                raise InvalidMeasurement(
                    f"CH{channel} 屏上数据为空。前导码:{self._last_preamble_text!r}"
                )
            return self._decode(channel, preamble, body)

        total = preamble.points
        if total <= 0:
            # 点数不可信时退回存储深度
            total = int(float(self.t.query(":ACQuire:MDEPth?", timeout=self.timeout)))
        if total <= 0:
            raise InvalidMeasurement(
                f"CH{channel} 无法确定记录长度。前导码:{self._last_preamble_text!r}、"
                f"MODE={self.t.query(':WAVeform:MODE?', timeout=self.timeout)!r}"
            )

        chunks: list[bytes] = []
        start = 1
        while start <= total:
            stop = min(start + chunk_points - 1, total)
            self.t.write(f":WAVeform:STARt {start}")
            self.t.write(f":WAVeform:STOP {stop}")
            body = self.t.query_block(":WAVeform:DATA?", timeout=timeout)
            if not body:
                raise TransportError(f"CH{channel} 在 {start}..{stop} 区间读回空块")
            chunks.append(body)
            start = stop + 1

        return self._decode(channel, preamble, b"".join(chunks))

    def _decode(self, channel: int, preamble: Preamble, body: bytes) -> Waveform:
        fmt = str(preamble.format).upper()
        if fmt == "1":          # 实测:固件 00.01.00 用数字编码,1 = WORD
            fmt = "WORD"
        points = preamble.points or len(body)
        code_max = 65535

        if fmt.startswith("WORD"):
            usable = len(body) - (len(body) % 2)
            codes = list(struct.unpack(f"<{usable // 2}H", body[:usable]))
        elif fmt.startswith("BYTE"):
            codes = list(body)
            code_max = 255
        elif fmt.startswith("ASC"):
            codes = [
                int(float(v)) for v in body.decode("ascii", "replace").split(",") if v.strip()
            ]
        else:
            # 部分固件用数字编码回报格式(MHO954 固件 00.01.00:1 = WORD)。
            # 与其猜数字含义,不如用「块字节数 ÷ 点数」反推字宽 —— 这是物理事实,
            # 与固件怎么命名无关。
            if points and len(body) >= 2 * points:
                codes = list(struct.unpack(f"<{points}H", body[: 2 * points]))
            elif points and len(body) >= points:
                codes = list(body[:points])
                code_max = 255
            else:
                raise TransportError(
                    f"无法解码波形:格式字段 {preamble.format!r} 无法识别,"
                    f"且块长度 {len(body)} 字节与点数 {points} 不匹配。前导码:{preamble}"
                )

        y_inc = preamble.y_increment
        volts = [(c - preamble.y_origin - preamble.y_reference) * y_inc for c in codes]
        x_inc = preamble.x_increment
        x_org = preamble.x_origin
        time_axis = [x_org + i * x_inc for i in range(len(volts))]
        return Waveform(
            channel=channel,
            time=time_axis,
            volts=volts,
            preamble=preamble,
            codes=codes,
            code_max=code_max,
        )

    # ------------------------------------------------------------- 内部
    @staticmethod
    def _check_channel(channel: int) -> None:
        if channel not in (1, 2, 3, 4):
            raise ValueError(f"通道号必须是 1~4,收到 {channel}")

    def _verify(
        self,
        actual: float,
        expected: float,
        what: str,
        *,
        absolute_tol: float | None = None,
    ) -> None:
        if absolute_tol is not None:
            ok = abs(actual - expected) <= absolute_tol + abs(expected) * 1e-6
        elif expected == 0:
            ok = abs(actual) <= 1e-9
        else:
            ok = abs(actual - expected) <= abs(expected) * self.readback_tolerance
        if not ok:
            message = f"{what}回读不符:设定 {expected:g},回读 {actual:g}"
            if self.strict:
                raise SettingMismatch(
                    message + " —— 指令可能被忽略,或被 AUToscale/其他设置覆盖"
                )
