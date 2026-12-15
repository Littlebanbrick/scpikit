"""驱动的正确性验证 —— 全部跑在假示波器上,不需要硬件也不需要网络。

运行::

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import math
import pathlib
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from scpikit.errors import InvalidMeasurement, SettingMismatch, TransportError  # noqa: E402
from scpikit.features import (
    clipping_metrics,  # noqa: E402
    clipping_metrics,
    find_minus_3db,
    measure_gain,
    project_tone,
)
from scpikit.instruments.base import Identity
from scpikit.instruments.scope.mho954 import MEMORY_DEPTHS, RigolMHO, snap_memory_depth
from scpikit.waveform import Preamble, Waveform  # noqa: E402
from scpikit.store import WaveformStore, channel_stats, new_trial  # noqa: E402
from scpikit.instruments.scope.fake import FakeRigolTransport
from scpikit.transport import BaseTransport  # noqa: E402


# ---------------------------------------------------------------- 测试替身
class CannedTransport(BaseTransport):
    """按脚本回放字节的传输层,用来单测 IEEE 块解析。"""

    def __init__(self, data: bytes) -> None:
        super().__init__()
        self._data = bytearray(data)
        self.sent: list[bytes] = []

    def _send(self, data: bytes) -> None:
        self.sent.append(data)

    def _recv(self, timeout: float) -> bytes:
        if not self._data:
            time.sleep(min(max(timeout, 0.0), 0.001))
            return b""
        chunk = bytes(self._data)
        self._data.clear()
        return chunk

    def _close(self) -> None:
        pass


def make_wave(volts: list[float], fs: float) -> Waveform:
    """构造一条 ±2 V 量程的波形,量程边界与真机同理由 preamble 推出。"""
    n = len(volts)
    y_inc = 4.0 / 65536.0          # 8 格 × 0.5 V/div = 4 V 满量程
    pre = Preamble(
        format="WORD", type="NORM", points=n, count=1,
        x_increment=1.0 / fs, x_origin=0.0, x_reference=0.0,
        y_increment=y_inc, y_origin=-2.0, y_reference=32768.0,
    )
    return Waveform(
        channel=1,
        time=[i / fs for i in range(n)],
        volts=list(volts),
        preamble=pre,
    )


def sine(amplitude: float, freq: float, fs: float, n: int, dc: float = 0.0) -> list[float]:
    return [dc + amplitude * math.sin(2.0 * math.pi * freq * i / fs) for i in range(n)]


# ---------------------------------------------------------------- 传输层
class TestIeeeBlock(unittest.TestCase):
    def test_short_block(self) -> None:
        payload = b"\x01\x02\x03\x04"
        block = b"#1" + b"4" + payload
        t = CannedTransport(block)
        self.assertEqual(t.read_block(timeout=1.0), payload)

    def test_multi_digit_length(self) -> None:
        payload = bytes(range(256)) * 5           # 1280 字节
        header = f"#{len(str(len(payload)))}{len(payload)}".encode()
        t = CannedTransport(header + payload)
        self.assertEqual(t.read_block(timeout=1.0), payload)

    def test_trailing_newline_consumed(self) -> None:
        """块尾多一个换行不能污染下一次查询。"""
        block = b"#1" + b"2" + b"\xAA\xBB" + b"\n" + b"OK\n"
        t = CannedTransport(block)
        self.assertEqual(t.read_block(timeout=1.0), b"\xAA\xBB")
        self.assertEqual(t.read_line(timeout=1.0), "OK")

    def test_non_block_raises(self) -> None:
        t = CannedTransport(b'-113,"Undefined header"\n')
        with self.assertRaises(TransportError):
            t.read_block(timeout=1.0)

    def test_text_query(self) -> None:
        t = CannedTransport(b"RIGOL TECHNOLOGIES,MHO954,X,00.01.00\n")
        self.assertEqual(
            t.query("*IDN?", timeout=1.0), "RIGOL TECHNOLOGIES,MHO954,X,00.01.00"
        )
        self.assertEqual(t.sent, [b"*IDN?\n"])


# ---------------------------------------------------------------- 基础解析
class TestParsing(unittest.TestCase):
    def test_identity(self) -> None:
        ident = Identity.parse("RIGOL TECHNOLOGIES,MHO954,MHO9B000000000,00.01.00")
        self.assertEqual(ident.vendor, "RIGOL TECHNOLOGIES")
        self.assertEqual(ident.model, "MHO954")
        self.assertEqual(ident.serial, "MHO9B000000000")
        self.assertEqual(ident.firmware, "00.01.00")

    def test_preamble(self) -> None:
        text = "WORD,NORM,10000,1,1e-06,-5e-03,0.0,6.1e-05,0.0,32768"
        pre = Preamble.parse(text)
        self.assertEqual(pre.format, "WORD")
        self.assertEqual(pre.points, 10000)
        self.assertAlmostEqual(pre.sample_rate, 1e6, places=3)

    def test_preamble_too_short(self) -> None:
        with self.assertRaises(TransportError):
            Preamble.parse("WORD,NORM,1")


# ---------------------------------------------------------------- 驱动
class TestRigolDriver(unittest.TestCase):
    def _driver(self, **kwargs: object) -> tuple[RigolMHO, FakeRigolTransport]:
        fake = FakeRigolTransport(**kwargs)  # type: ignore[arg-type]
        return RigolMHO(fake), fake

    def test_identify(self) -> None:
        driver, _ = self._driver()
        ident = driver.identify()
        self.assertEqual(ident.model, "MHO954")
        self.assertEqual(ident.serial, "MHO9B000000000")

    def test_single_capture_polls_trigger_status(self) -> None:
        """必须轮询 :TRIGger:STATus?,否则读到的是上一轮的旧波形。"""
        driver, fake = self._driver(trigger_polls=3)
        driver.single_capture(timeout=2.0, poll_interval=0.001)
        polls = [c for c in fake.commands if "STAT" in c.upper()]
        self.assertGreaterEqual(len(polls), 3)
        self.assertEqual(fake.trigger["status"], "STOP")
        self.assertIn(":SINGle", fake.commands)

    def test_single_capture_times_out(self) -> None:
        driver, fake = self._driver(trigger_polls=10_000)
        with self.assertRaises(InvalidMeasurement):
            driver.single_capture(timeout=0.2, poll_interval=0.001)

    def test_single_capture_auto_sweep_is_invalid(self) -> None:
        driver, _ = self._driver(auto_sweep=True)
        with self.assertRaises(InvalidMeasurement):
            driver.single_capture(timeout=0.2, poll_interval=0.001)

    def test_channel_readback_ok(self) -> None:
        driver, fake = self._driver()
        driver.set_channel(1, scale=1.0, coupling="DC", probe=10)
        self.assertAlmostEqual(float(fake.channels[1]["scale"]), 1.0, places=9)
        self.assertEqual(fake.channels[1]["coupling"], "DC")
        self.assertAlmostEqual(float(fake.channels[1]["probe"]), 10.0, places=9)

    def test_channel_mismatch_raises(self) -> None:
        """量程没生效必须立刻报错,不能默默跑完一整批实验。"""
        driver, _ = self._driver(honor_scale=False)
        with self.assertRaises(SettingMismatch):
            driver.set_channel(1, scale=2.5)

    def test_memory_depth_mismatch_raises(self) -> None:
        driver, _ = self._driver(honor_memory_depth=False, memory_depth=10_000)
        with self.assertRaises(SettingMismatch):
            driver.set_acquire(memory_depth=100_000)

    def test_memory_depth_ok(self) -> None:
        driver, fake = self._driver(memory_depth=10_000)
        driver.set_acquire(memory_depth=100_000)
        self.assertEqual(int(fake.acquire["mdepth"]), 100_000)

    def test_timebase_and_sample_rate(self) -> None:
        """采样率 = 存储深度 / (10 格 × 时基),这是真机的物理关系。"""
        driver, _ = self._driver(memory_depth=100_000, timebase_scale=1e-3)
        driver.set_acquire(memory_depth=100_000)
        driver.set_timebase(1e-3)
        self.assertAlmostEqual(driver.get_sample_rate(), 1e7, delta=1.0)

    def test_configure_for_measurement_snapshot(self) -> None:
        driver, fake = self._driver()
        snap = driver.configure_for_measurement(
            channels=(1, 2), vertical_scale=0.5, timebase_scale=1e-3, memory_depth=10_000
        )
        self.assertEqual(snap["serial"], "MHO9B000000000")
        self.assertEqual(snap["memory_depth"], 10_000)
        self.assertEqual(set(snap["channels"]), {"1", "2"})
        self.assertEqual(fake.channels[3]["display"], "OFF")
        self.assertEqual(fake.channels[4]["display"], "OFF")
        self.assertEqual(fake.channels[1]["display"], "ON")


# ---------------------------------------------------------------- 读波形
class TestWaveformRead(unittest.TestCase):
    def test_normal_mode(self) -> None:
        # 存储深度 1000、时基 1 ms/div → 窗口 10 ms、采样率 100 kSa/s
        fake = FakeRigolTransport(
            memory_depth=1_000, timebase_scale=1e-3,
            channel_scale=0.5, signal_freq=1_000.0, amplitude_v=0.2,
        )
        driver = RigolMHO(fake)
        driver.set_acquire(memory_depth=1_000)
        driver.set_timebase(1e-3)
        driver.set_channel(1, scale=0.5)
        driver.single_capture(timeout=2.0, poll_interval=0.001)

        wave = driver.read_waveform(1)
        self.assertEqual(wave.points, 1000)
        self.assertAlmostEqual(wave.sample_rate, 1e5, delta=1.0)
        # 真机固件回数字编码 1(=WORD);波形解码靠块长度反推,不依赖这个字符串
        self.assertIn(wave.preamble.format.upper(), ("1", "WORD"))
        # 10 个周期,幅值应能准确恢复
        amp, _ = project_tone(wave.volts, wave.sample_rate, 1_000.0)
        self.assertAlmostEqual(amp, 0.2, delta=0.004)

    def test_time_axis_comes_from_preamble(self) -> None:
        fake = FakeRigolTransport(memory_depth=1_000, timebase_scale=1e-3)
        driver = RigolMHO(fake)
        driver.set_acquire(memory_depth=1_000)
        driver.set_timebase(1e-3)
        wave = driver.read_waveform(1)
        step = wave.time[1] - wave.time[0]
        self.assertAlmostEqual(step, 1.0 / 1e5, delta=1e-12)
        self.assertAlmostEqual(wave.time[0], wave.preamble.x_origin, delta=1e-12)

    def test_raw_mode_chunked(self) -> None:
        """RAW 模式按块读,总点数必须等于存储深度,且跨块拼接正确。"""
        fake = FakeRigolTransport(
            memory_depth=10_000, timebase_scale=1e-3,
            channel_scale=0.5, signal_freq=1_000.0, amplitude_v=0.2,
        )
        driver = RigolMHO(fake)
        driver.set_acquire(memory_depth=10_000)
        driver.set_timebase(1e-3)
        driver.set_channel(1, scale=0.5)
        driver.single_capture(timeout=2.0, poll_interval=0.001)

        wave = driver.read_waveform(1, raw=True, chunk_points=3_000)
        self.assertEqual(wave.points, 10_000)
        starts = [c for c in fake.commands if c.upper().startswith(":WAV")]
        self.assertTrue(any("STARt" in c for c in starts))
        # 采样率 1 MSa/s,10 ms 窗口 → 10 个 1 kHz 周期
        amp, _ = project_tone(wave.volts, wave.sample_rate, 1_000.0)
        self.assertAlmostEqual(amp, 0.2, delta=0.004)

    def test_12bit_codes_are_16bit(self) -> None:
        """12 bit 仪器必须按 WORD 读取,BYTE 会白丢 4 bit 分辨率。"""
        fake = FakeRigolTransport(memory_depth=1_000, timebase_scale=1e-3)
        driver = RigolMHO(fake)
        driver.set_acquire(memory_depth=1_000)
        wave = driver.read_waveform(1)
        self.assertTrue(any(c == ":WAVeform:FORMat WORD" for c in fake.commands))
        self.assertGreater(max(wave.codes), 255)


# ---------------------------------------------------------------- 特征
class TestFeatures(unittest.TestCase):
    def test_project_tone_recovers_amplitude(self) -> None:
        fs, freq, amp, n = 1e5, 1_000.0, 0.25, 1_000
        got, phase = project_tone(sine(amp, freq, fs, n), fs, freq)
        self.assertAlmostEqual(got, amp, delta=1e-6)
        # 相位以余弦为基准:纯正弦对应 +90°
        self.assertAlmostEqual(phase, 90.0, delta=1e-6)

    def test_project_tone_is_noise_robust(self) -> None:
        """噪声落在别的频点,不该污染基波幅值。"""
        fs, freq, amp, n = 1e5, 1_000.0, 0.25, 1_000
        noisy = [
            v + 0.05 * math.sin(2.0 * math.pi * 7_000.0 * i / fs)
            for i, v in enumerate(sine(amp, freq, fs, n))
        ]
        got, _ = project_tone(noisy, fs, freq)
        self.assertAlmostEqual(got, amp, delta=1e-6)

    def test_measure_gain(self) -> None:
        fs, freq, n = 1e5, 1_000.0, 1_000
        vin = make_wave(sine(0.1, freq, fs, n), fs)
        vout = make_wave(sine(0.4, freq, fs, n), fs)
        m = measure_gain(vin, vout, freq)
        self.assertTrue(m.valid, m.invalid_reason)
        self.assertAlmostEqual(m.gain, 4.0, delta=1e-3)
        self.assertAlmostEqual(m.gain_db, 12.041, delta=0.01)

    def test_measure_gain_flags_weak_excitation(self) -> None:
        fs, freq, n = 1e5, 1_000.0, 1_000
        vin = make_wave(sine(1e-4, freq, fs, n), fs)
        vout = make_wave(sine(4e-4, freq, fs, n), fs)
        m = measure_gain(vin, vout, freq)
        self.assertFalse(m.valid)
        self.assertIn("激励过弱", m.invalid_reason)

    def test_measure_gain_flags_dead_output(self) -> None:
        """输出这一路没信号时必须判无效 —— 只看输入会得到"增益≈0"的自洽错解。"""
        fs, freq, n = 1e5, 1_000.0, 1_000
        vin = make_wave(sine(0.1, freq, fs, n), fs)
        vout = make_wave([5e-5] * n, fs)      # 输出通道没接,只剩噪声残值
        m = measure_gain(vin, vout, freq)
        self.assertFalse(m.valid)
        self.assertIn("输出几乎没有信号", m.invalid_reason)

    def test_measure_gain_flags_output_below_range_fraction(self) -> None:
        """幅度量不出来是一回事,量出来但只占量程千分之几是另一回事。"""
        fs, freq, n = 1e5, 1_000.0, 1_000
        vin = make_wave(sine(0.1, freq, fs, n), fs)
        # 同一路信号,但量程被设成 ±20 V(5 V/div):5 mV 只占量程的 0.01%
        pre = Preamble(
            format="WORD", type="NORM", points=n, count=1,
            x_increment=1.0 / fs, x_origin=0.0, x_reference=0.0,
            y_increment=40.0 / 65536.0, y_origin=-20.0, y_reference=32768.0,
        )
        vout = Waveform(
            channel=2, time=[i / fs for i in range(n)],
            volts=sine(5e-3, freq, fs, n), preamble=pre,
        )
        m = measure_gain(vin, vout, freq)
        self.assertFalse(m.valid)
        self.assertIn("量程", m.invalid_reason)

    def test_measure_gain_flags_clipping(self) -> None:
        fs, freq, n = 1e5, 1_000.0, 1_000
        vin = make_wave(sine(0.1, freq, fs, n), fs)
        # 明显削顶:±0.4 V 的信号被 0.2 V 的边界压平
        clipped = [max(-0.2, min(0.2, v)) for v in sine(0.4, freq, fs, n)]
        vout = make_wave(clipped, fs)
        m = measure_gain(vin, vout, freq)
        self.assertFalse(m.valid)
        self.assertTrue(
            "平顶" in m.invalid_reason or "量程边界" in m.invalid_reason, m.invalid_reason
        )

    def test_clipping_metrics_on_saturated_wave(self) -> None:
        fake = FakeRigolTransport(
            memory_depth=1_000, timebase_scale=1e-3,
            channel_scale=0.05,               # ±0.2 V 满量程
            signal_freq=1_000.0, amplitude_v=0.5,
        )
        driver = RigolMHO(fake)
        driver.set_acquire(memory_depth=1_000)
        driver.set_timebase(1e-3)
        driver.set_channel(1, scale=0.05)
        wave = driver.read_waveform(1)
        metrics = clipping_metrics(wave)
        self.assertGreater(metrics["at_ceiling"], 0.01)
        self.assertGreater(metrics["at_floor"], 0.01)

    def test_find_minus_3db(self) -> None:
        points = [(100.0, 2.0), (1_000.0, 2.0), (2_000.0, 2.0 / math.sqrt(2)), (4_000.0, 0.5)]
        self.assertAlmostEqual(find_minus_3db(points) or 0.0, 2_000.0, delta=1.0)

    def test_find_minus_3db_returns_none_when_out_of_range(self) -> None:
        self.assertIsNone(find_minus_3db([(100.0, 2.0), (200.0, 1.9)]))


# ---------------------------------------------------------------- 落盘
class TestStore(unittest.TestCase):
    def test_save_and_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WaveformStore(tmp)
            fs, freq, n = 1e5, 1_000.0, 200
            vin = make_wave(sine(0.1, freq, fs, n), fs)
            vout = make_wave(sine(0.4, freq, fs, n), fs)
            vin.channel, vout.channel = 1, 2

            record = new_trial("exp01", 1, {"gain_code": 4, "filter_code": 2})
            features = measure_gain(vin, vout, freq).as_dict()
            record.features = features
            record.valid = bool(features["valid"])

            paths = store.save_trial(record, {1: vin, 2: vout})
            self.assertIn("waveform", paths)
            self.assertTrue(paths["waveform"].endswith(".csv.gz"))

            rows = store.iter_manifest()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["config"]["gain_code"], 4)

            data = store.read_csv("exp01", record.trial_id)
            self.assertEqual(len(data["time_s"]), n)
            self.assertEqual(len(data["ch1_v"]), n)
            self.assertEqual(len(data["ch2_v"]), n)
            self.assertAlmostEqual(max(abs(v) for v in data["ch2_v"]), 0.4, delta=0.01)
            meta = data["_meta"]
            self.assertEqual(meta["channels"], "ch1,ch2")  # type: ignore[index]

            again = measure_gain(
                make_wave(data["ch1_v"], fs),  # type: ignore[arg-type]
                make_wave(data["ch2_v"], fs),  # type: ignore[arg-type]
                freq,
            )
            self.assertAlmostEqual(again.gain, 4.0, delta=0.01)

    def test_mismatched_channel_length_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WaveformStore(tmp)
            record = new_trial("exp02", 1)
            w1 = make_wave([0.0] * 10, 1e3)
            w2 = make_wave([0.0] * 11, 1e3)
            w1.channel, w2.channel = 1, 2
            with self.assertRaises(ValueError):
                store.save_trial(record, {1: w1, 2: w2})

    def test_manifest_survives_appends(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WaveformStore(tmp)
            for i in range(3):
                store.append_manifest(new_trial("exp03", i))
            self.assertEqual([r["index"] for r in store.iter_manifest()], [0, 1, 2])

    def test_channel_stats_from_stored_csv(self) -> None:
        """从落盘的 CSV 流式算均值/方差,结果要和解析式对得上。"""
        with tempfile.TemporaryDirectory() as tmp:
            store = WaveformStore(tmp)
            fs, freq, n = 1e5, 1_000.0, 10_000
            w1 = make_wave(sine(0.1, freq, fs, n), fs)
            w2 = make_wave([3.0 + v for v in sine(0.2, freq, fs, n)], fs)
            w1.channel, w2.channel = 1, 2
            record = new_trial("exp04", 1)
            paths = store.save_trial(record, {1: w1, 2: w2})

            stats = channel_stats(pathlib.Path(tmp) / paths["waveform"])
            self.assertEqual(stats["ch1_v"].points, n)
            self.assertAlmostEqual(stats["ch1_v"].mean, 0.0, delta=1e-6)
            self.assertAlmostEqual(stats["ch1_v"].ac_rms, 0.1 / math.sqrt(2), delta=1e-4)
            self.assertAlmostEqual(stats["ch1_v"].peak_to_peak, 0.2, delta=2e-3)
            # 带 3 V 直流的通道:均值就是直流,标准差不受直流影响
            self.assertAlmostEqual(stats["ch2_v"].mean, 3.0, delta=1e-6)
            self.assertAlmostEqual(stats["ch2_v"].std, 0.2 / math.sqrt(2), delta=1e-4)
            self.assertAlmostEqual(stats["ch2_v"].minimum, 2.8, delta=2e-3)

    def test_channel_stats_streams_large_file(self) -> None:
        """流式统计不该把整表读进内存 —— 大文件也能跑完且点数正确。"""
        with tempfile.TemporaryDirectory() as tmp:
            store = WaveformStore(tmp)
            n = 200_000
            w1 = make_wave([0.0] * n, 1e6)
            w1.channel = 1
            record = new_trial("exp05", 1)
            paths = store.save_trial(record, {1: w1})
            stats = channel_stats(pathlib.Path(tmp) / paths["waveform"])
            self.assertEqual(stats["ch1_v"].points, n)





# ---------------------------------------------------------------- 链式指令
class TestChainedCommands(unittest.TestCase):
    """链式指令的实测依据(MHO954):设置会被逐条执行、查询回一行分号分隔。

    这一组测试是针对一个真实盲区补的:此前驱动每次回读都要 N 次往返,
    改成链式后若应答拆分出错,会静默地把值赋给错误字段。
    """

    def test_query_many_splits_on_semicolon(self) -> None:
        fake = FakeRigolTransport(memory_depth=1_000, timebase_scale=1e-3)
        values = fake.query_many(
            [":CHANnel1:SCALe?", ":CHANnel1:COUPling?", ":CHANnel1:DISPlay?"]
        )
        self.assertEqual(len(values), 3)
        self.assertAlmostEqual(float(values[0]), 0.5, places=6)
        self.assertEqual(values[1], "DC")
        self.assertIn(values[2].upper(), ("1", "ON"), "真机 DISPlay 回 1/0")

    def test_query_many_rejects_count_mismatch(self) -> None:
        """回读项数与请求不一致必须报错,不能错位赋值。"""
        fake = FakeRigolTransport(memory_depth=1_000, timebase_scale=1e-3)
        with self.assertRaises(TransportError):
            fake.query_many([":CHANnel1:SCALe?", ":NOSuchCommand?"])

    def test_write_many_sends_one_message(self) -> None:
        fake = FakeRigolTransport(memory_depth=1_000, timebase_scale=1e-3)
        before = len(fake.commands)
        fake.write_many([":CHANnel1:SCALe 0.2", ":CHANnel1:OFFSet 0.1"])
        self.assertEqual(len(fake.commands) - before, 1)
        self.assertIn(";", fake.commands[-1])
        self.assertAlmostEqual(float(fake.channels[1]["scale"]), 0.2, places=6)
        self.assertAlmostEqual(float(fake.channels[1]["offset"]), 0.1, places=6)

    def test_set_channel_is_one_write_plus_one_readback(self) -> None:
        fake = FakeRigolTransport(memory_depth=1_000, timebase_scale=1e-3)
        driver = RigolMHO(fake)
        before = len(fake.commands)
        driver.set_channel(1, scale=0.2, offset=0.1, coupling="DC", probe=10)
        sent = fake.commands[before:]
        self.assertEqual(len(sent), 2, f"期望 1 写 + 1 回读,实际 {sent}")
        self.assertIn(";", sent[0])
        self.assertIn(";", sent[1])

    def test_get_channel_is_single_query(self) -> None:
        fake = FakeRigolTransport(memory_depth=1_000, timebase_scale=1e-3)
        driver = RigolMHO(fake)
        before = len(fake.commands)
        cfg = driver.get_channel(2)
        sent = fake.commands[before:]
        self.assertEqual(len(sent), 1, f"期望 1 次链式查询,实际 {sent}")
        self.assertEqual(sent[0].count(";"), 5)   # 六项
        self.assertAlmostEqual(float(cfg["scale_v_per_div"]), 0.5, places=6)
        self.assertEqual(cfg["display"], "ON")

    def test_configure_for_measurement_stops_first(self) -> None:
        """先 STOP 再改档位 —— 实测运行中改档曾触发 -200 错误。"""
        fake = FakeRigolTransport(memory_depth=1_000, timebase_scale=1e-3)
        driver = RigolMHO(fake)
        before = len(fake.commands)
        driver.configure_for_measurement(
            channels=(1, 2), vertical_scale=0.2, timebase_scale=1e-3, memory_depth=10_000
        )
        sent = fake.commands[before:]
        self.assertTrue(sent[0].startswith(":STOP"), f"第一条应为 :STOP,实际 {sent[0]}")
        self.assertIn(":CHANnel2:PROBe", sent[0], "设置应全部合并在第一条消息里")
        self.assertTrue(sent[1].startswith(":ACQuire:MDEPth?"), "第二条应是回读校验")
        self.assertIn(";", sent[1])
        # 其后的查询来自 snapshot(),不影响上面的断言
        self.assertAlmostEqual(float(fake.channels[1]["scale"]), 0.2, places=6)
        self.assertEqual(int(fake.acquire["mdepth"]), 10_000)

    def test_configure_rejects_depth_mismatch(self) -> None:
        fake = FakeRigolTransport(
            memory_depth=10_000, timebase_scale=1e-3, honor_memory_depth=False
        )
        driver = RigolMHO(fake)
        with self.assertRaises(SettingMismatch):
            driver.configure_for_measurement(
                channels=(1,), vertical_scale=0.2, timebase_scale=1e-3,
                memory_depth=100_000,
            )


# ---------------------------------------------------------------- 错误队列
class TestErrorQueue(unittest.TestCase):
    """:SYSTem:ERRor? 是 FIFO,每次只取一条。只读一次会误判"刚出错"。"""

    def test_single_read_only_pops_one(self) -> None:
        fake = FakeRigolTransport(memory_depth=1_000, timebase_scale=1e-3)
        fake.error_queue = ['-200,"Command execute failed"', '-113,"Undefined header"']
        driver = RigolMHO(fake)
        self.assertIn("-200", driver.check_errors())
        self.assertIn("-113", driver.check_errors())
        self.assertTrue(driver.check_errors().startswith("0,"))

    def test_drain_returns_all_history_then_clean(self) -> None:
        fake = FakeRigolTransport(memory_depth=1_000, timebase_scale=1e-3)
        fake.error_queue = [f'-200,"Command execute failed"' for _ in range(17)]
        driver = RigolMHO(fake)
        errors = driver.drain_errors()
        self.assertEqual(len(errors), 17, "应清空全部历史错误")
        self.assertEqual(driver.drain_errors(), [], "清空后再清应为空")

    def test_drain_on_clean_queue(self) -> None:
        fake = FakeRigolTransport(memory_depth=1_000, timebase_scale=1e-3)
        self.assertEqual(RigolMHO(fake).drain_errors(), [])


# ---------------------------------------------------------------- 存储深度白名单
class TestMemoryDepthWhitelist(unittest.TestCase):
    """存储深度只能取枚举档位。给 20000 这种值,真机会向下改成 10000 并报 -222。"""

    def test_snap_rounds_up_to_legal_value(self) -> None:
        self.assertEqual(snap_memory_depth(20_000), 100_000)
        self.assertEqual(snap_memory_depth(10_000), 10_000)
        self.assertEqual(snap_memory_depth(500), 1_000)
        self.assertEqual(snap_memory_depth(150_000), 1_000_000)

    def test_snap_clamps_at_upper_bound(self) -> None:
        self.assertEqual(snap_memory_depth(200_000_000), MEMORY_DEPTHS[-1])

    def test_set_acquire_never_writes_illegal_depth(self) -> None:
        """驱动自己先吸附,所以仪器永远不会见到非法值。"""
        fake = FakeRigolTransport(memory_depth=10_000, timebase_scale=1e-3)
        RigolMHO(fake).set_acquire(memory_depth=20_000)
        self.assertEqual(int(fake.acquire["mdepth"]), 100_000)
        self.assertEqual(fake.error_queue, [], "不应触发 -222")

    def test_instrument_rejects_illegal_depth_with_222(self) -> None:
        """未经吸附直接写非法值时,复现真机行为:钳位 + -222。"""
        fake = FakeRigolTransport(memory_depth=10_000, timebase_scale=1e-3)
        fake.write(":ACQuire:MDEPth 20000")
        self.assertEqual(int(fake.acquire["mdepth"]), 10_000)
        self.assertIn("-222", fake.error_queue[0])

    def test_configure_snaps_and_succeeds(self) -> None:
        fake = FakeRigolTransport(memory_depth=10_000, timebase_scale=1e-3)
        snap = RigolMHO(fake).configure_for_measurement(
            channels=(1,), vertical_scale=0.2, timebase_scale=1e-3, memory_depth=20_000
        )
        self.assertEqual(snap["memory_depth"], 100_000)
        self.assertEqual(fake.error_queue, [])


# ---------------------------------------------------------------- 量程边界
class TestRangeLimitsWithNumericFormat(unittest.TestCase):
    """固件用数字回报格式时,量程边界不能退化成 8 bit 的上限。

    真机 bug 重现:格式字段是 "1"(WORD),而旧代码用 format.startswith("WORD")
    判断位宽,于是取 255 当上限,算出的"天花板"低于全部样本,
    一条正常正弦被判成 100% 削顶。
    """

    def _read(self, numeric: bool):
        fake = FakeRigolTransport(
            memory_depth=10_000, timebase_scale=1e-3, channel_scale=0.2,
            signal_freq=1_000.0, amplitude_v=0.5, numeric_format=numeric,
        )
        driver = RigolMHO(fake)
        driver.set_acquire(memory_depth=10_000)
        driver.set_timebase(1e-3)
        return driver.read_waveform(1, raw=True)

    def test_ceiling_matches_word_range(self) -> None:
        for numeric in (False, True):
            wave = self._read(numeric)
            # 0.2 V/div × 8 格 = 1.6 V 满量程,共 ±0.8 V
            self.assertAlmostEqual(wave.v_ceiling, 0.8, delta=0.01)
            self.assertAlmostEqual(wave.v_floor, -0.8, delta=0.01)

    def test_clean_sine_not_flagged_as_clipping(self) -> None:
        for numeric in (False, True):
            wave = self._read(numeric)
            metrics = clipping_metrics(wave)
            self.assertEqual(metrics["at_ceiling"], 0.0)
            self.assertEqual(metrics["at_floor"], 0.0)

    def test_code_max_reflects_decoded_width(self) -> None:
        self.assertEqual(self._read(False).code_max, 65535)


# ---------------------------------------------------------------- 前导码点数不可信
class ZeroPointsFake(FakeRigolTransport):
    """照抄真机行为:``NORMal`` 模式下前导码把点数报成 0。"""

    def _preamble_text(self) -> str:
        text = super()._preamble_text()
        parts = text.strip().split(",")
        parts[2] = "0"
        return ",".join(parts) + "\n"


class TestPreamblePointsUntrusted(unittest.TestCase):
    """驱动不能依赖前导码的点数。

    真机实测:模值 10000、通道开着、MODE=NORM,而前导码里 points 是 **0**。
    照它去算会直接判"没有可读数据",把一条正常波形当成故障。
    """

    def _driver(self) -> tuple[RigolMHO, ZeroPointsFake]:
        fake = ZeroPointsFake(
            memory_depth=10_000, timebase_scale=1e-3,
            amplitude_v=0.2, numeric_format=True,
        )
        driver = RigolMHO(fake)
        driver.set_acquire(memory_depth=10_000)
        driver.set_timebase(1e-3)
        return driver, fake

    def test_screen_read_ignores_zero_points(self) -> None:
        driver, _ = self._driver()
        wave = driver.read_waveform(1)
        self.assertGreater(wave.points, 0, "屏上数据应读回实际长度,而不是 0")
        self.assertAlmostEqual(max(abs(v) for v in wave.volts), 0.2, delta=0.01)

    def test_raw_read_falls_back_to_memory_depth(self) -> None:
        driver, _ = self._driver()
        wave = driver.read_waveform(1, raw=True)
        self.assertEqual(wave.points, 10_000, "点数不可信时应退回存储深度")

    def test_code_max_still_16bit(self) -> None:
        driver, _ = self._driver()
        self.assertEqual(driver.read_waveform(1).code_max, 65535)


# ---------------------------------------------------------------- 采集新鲜度
class StaleScopeFake(FakeRigolTransport):
    """永远返回同一帧 —— 模拟"示波器没有产生新采集"的真机故障。"""

    def _waveform_bytes(self, start: int, stop: int) -> bytes:
        self._frame_noise = 0          # 固定抖动,帧帧相同
        return super()._waveform_bytes(start, stop)


class FirstFrameStaleFake(FakeRigolTransport):
    """把第一帧的抖动固定成一个特殊值,模拟"连接后缓冲区里躺着上一轮的旧帧"。"""

    def _waveform_bytes(self, start: int, stop: int) -> bytes:
        if not getattr(self, "_stale_served", False):
            self._stale_served = True
            saved = self._frame_noise
            self._frame_noise = 999_983
            try:
                return super()._waveform_bytes(start, stop)
            finally:
                self._frame_noise = saved
        return super()._waveform_bytes(start, stop)


class TestFreshness(unittest.TestCase):
    """``acquire_screen`` 必须证明拿到的是**新**采集。

    真机踩过:通道上什么都没接,却连续读到同一个 500.852 mV 的旧帧,
    而"点数 > 0"这个判据一路放行 —— 数据看着正常,全是错的。
    """

    def test_normal_scope_returns_fresh_frames(self) -> None:
        fake = FakeRigolTransport(memory_depth=10_000, timebase_scale=1e-3, amplitude_v=0.1)
        driver = RigolMHO(fake)
        driver.set_acquire(memory_depth=10_000)
        first = driver.acquire_screen(1)
        second = driver.acquire_screen(1)
        self.assertNotEqual(first.codes[:64], second.codes[:64], "两次采集应拿到不同的帧")

    def test_stale_scope_raises_instead_of_returning_old_data(self) -> None:
        """永远返回同一帧的示波器必须报错,绝不当成功返回。

        注意它连"首次读取的基线"都建立不起来 —— 两次预热帧就已经相同了。
        """
        fake = StaleScopeFake(memory_depth=10_000, timebase_scale=1e-3, amplitude_v=0.1)
        driver = RigolMHO(fake)
        driver.set_acquire(memory_depth=10_000)
        with self.assertRaises(InvalidMeasurement) as ctx:
            driver.acquire_screen(1, dwells=(0.001, 0.001, 0.001))
        self.assertIn("新数据", str(ctx.exception))

    def test_first_frame_is_discarded(self) -> None:
        """首次读取没有对照基线,缓冲区里的旧帧必须被丢弃、重采一次。

        真机实测:连接后第一次读拿到的是上一个会话留下的 500 mV,而后续几次是噪声。
        """
        reference = FirstFrameStaleFake(
            memory_depth=10_000, timebase_scale=1e-3, amplitude_v=0.1
        )
        # 直接调传输层的块读取来拿到那一帧"旧数据"(不能用驱动的 read_waveform,
        # 因为它会先设格式/模式,那一步也会消耗掉这个假仪器的"首帧")
        reference.write(":WAVeform:SOURce CHANnel1")
        reference.write(":WAVeform:FORMat WORD")
        reference.write(":WAVeform:MODE NORMal")
        stale_codes = list(reference.query_block(":WAVeform:DATA?"))[:128:2]

        fresh_fake = FirstFrameStaleFake(
            memory_depth=10_000, timebase_scale=1e-3, amplitude_v=0.1
        )
        driver = RigolMHO(fresh_fake)
        driver.set_acquire(memory_depth=10_000)
        got = driver.acquire_screen(1, dwells=(0.001, 0.001))
        self.assertNotEqual(list(got.codes[:64]), list(stale_codes), "不应返回那一帧旧数据")

    def test_fake_produces_different_frames(self) -> None:
        """假仪器必须模拟 ADC 噪声:每帧不同,否则新鲜度校验无法通过。"""
        fake = FakeRigolTransport(memory_depth=10_000, timebase_scale=1e-3, amplitude_v=0.1)
        driver = RigolMHO(fake)
        driver.set_acquire(memory_depth=10_000)
        frames = [driver.read_waveform(1, raw=True).codes[:64] for _ in range(3)]
        self.assertEqual(len({tuple(f) for f in frames}), 3, "三帧应互不相同")


if __name__ == "__main__":






    unittest.main(verbosity=2)
