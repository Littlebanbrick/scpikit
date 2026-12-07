"""SDG3162X 驱动的测试。全部跑在假发生器上,不需要硬件。

重点覆盖两个会静默算错的陷阱:
  * ``AMP`` 是峰峰值而不是幅度;
  * 幅度超范围会被静默钳位(错误队列仍报 No error),必须靠回读校验拦住。
"""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from scpikit.errors import SettingMismatch, TransportError  # noqa: E402
from scpikit.instruments.generator import FakeSdg3162X, Sdg3162X  # noqa: E402


class TestIdentityAndErrors(unittest.TestCase):
    def test_identify_parses_siglent_idn(self) -> None:
        with FakeSdg3162X() as fake:
            ident = Sdg3162X(fake).identify()
        self.assertEqual(ident.model, "SDG3162X")
        self.assertEqual(ident.firmware, "1.1.1.7R3")

    def test_drain_errors_returns_all_then_clean(self) -> None:
        with FakeSdg3162X() as fake:
            fake.error_queue = [f'-113,"Undefined header;C1:PHAS?"'] * 3
            driver = Sdg3162X(fake)
            errors = driver.drain_errors()
            self.assertEqual(len(errors), 3)
            self.assertIn("C1:PHAS?", errors[0], "鼎阳会把出错指令原样带回")
            self.assertEqual(driver.drain_errors(), [])

    def test_unknown_command_raises_and_is_queued(self) -> None:
        with FakeSdg3162X() as fake:
            driver = Sdg3162X(fake)
            with self.assertRaises(TransportError):
                fake.query("C1:PHAS?")
            self.assertIn("C1:PHAS?", driver.drain_errors()[0])

    def test_wait_ready(self) -> None:
        with FakeSdg3162X() as fake:
            Sdg3162X(fake).wait_ready()   # 不抛异常即通过


class TestAmplitudeIsPeakToPeak(unittest.TestCase):
    """``AMP`` 是峰峰值。按"幅度"理解会让所有增益读数大一半。"""

    def test_1vpp_gives_half_volt_peaks(self) -> None:
        with FakeSdg3162X() as fake:
            state = Sdg3162X(fake).set_waveform(1, freq_hz=1_000, amplitude_vpp=1.0)
        self.assertAlmostEqual(state["amplitude_vpp"], 1.0, places=6)
        self.assertAlmostEqual(state["high_v"], 0.5, places=6)
        self.assertAlmostEqual(state["low_v"], -0.5, places=6)
        self.assertAlmostEqual(state["amplitude_vrms"], 1.0 / (2 * 2 ** 0.5), places=6)

    def test_offset_shifts_levels_not_amplitude(self) -> None:
        with FakeSdg3162X() as fake:
            state = Sdg3162X(fake).set_waveform(
                1, freq_hz=1_000, amplitude_vpp=2.0, offset_v=0.3
            )
        self.assertAlmostEqual(state["amplitude_vpp"], 2.0, places=6)
        self.assertAlmostEqual(state["high_v"], 1.3, places=6)
        self.assertAlmostEqual(state["low_v"], -0.7, places=6)


class TestWaveformVerification(unittest.TestCase):
    def test_round_trip(self) -> None:
        with FakeSdg3162X() as fake:
            driver = Sdg3162X(fake)
            state = driver.set_waveform(2, freq_hz=12_345.0, amplitude_vpp=0.5, offset_v=0.1)
            self.assertAlmostEqual(state["freq_hz"], 12_345.0, places=3)
            self.assertAlmostEqual(state["amplitude_vpp"], 0.5, places=6)

    def test_silent_clamp_is_caught(self) -> None:
        """请求 1 mVpp,真机会静默改成 2 mVpp 且不报错 —— 必须由回读校验拦住。"""
        with FakeSdg3162X() as fake:
            with self.assertRaises(SettingMismatch) as ctx:
                Sdg3162X(fake).set_waveform(1, freq_hz=1_000, amplitude_vpp=0.001)
            self.assertIn("越界", str(ctx.exception))

    def test_max_amplitude_clamp_is_caught(self) -> None:
        with FakeSdg3162X() as fake:
            with self.assertRaises(SettingMismatch):
                Sdg3162X(fake).set_waveform(1, freq_hz=1_000, amplitude_vpp=50.0)

    def test_non_positive_amplitude_rejected(self) -> None:
        with FakeSdg3162X() as fake:
            with self.assertRaises(ValueError):
                Sdg3162X(fake).set_waveform(1, freq_hz=1_000, amplitude_vpp=0.0)


class TestOutputAndLoad(unittest.TestCase):
    def test_output_on_off(self) -> None:
        with FakeSdg3162X() as fake:
            driver = Sdg3162X(fake)
            self.assertFalse(driver.set_output(1, False)["on"])
            self.assertTrue(driver.set_output(1, True)["on"])

    def test_load_high_z_and_50(self) -> None:
        with FakeSdg3162X() as fake:
            driver = Sdg3162X(fake)
            self.assertIsNone(driver.set_load(1, None)["load"])
            self.assertAlmostEqual(float(driver.set_load(1, 50)["load"]), 50.0, places=3)

    def test_load_change_changes_max_amplitude(self) -> None:
        """换到 50 Ω 负载后上限从 20 Vpp 降到 10 Vpp —— 幅度范围随负载变化。"""
        with FakeSdg3162X() as fake:
            driver = Sdg3162X(fake)
            self.assertAlmostEqual(driver.get_waveform(1)["max_output_vpp"], 20.0, places=3)
            driver.set_load(1, 50)
            self.assertAlmostEqual(driver.get_waveform(1)["max_output_vpp"], 10.0, places=3)

    def test_safe_off_closes_all_channels(self) -> None:
        with FakeSdg3162X() as fake:
            driver = Sdg3162X(fake)
            self.assertEqual(driver.safe_off(), [])
            for channel in (1, 2):
                self.assertFalse(driver.get_output(channel)["on"])

    def test_snapshot_contains_both_channels(self) -> None:
        with FakeSdg3162X() as fake:
            snap = Sdg3162X(fake).snapshot()
        self.assertEqual(set(snap["channels"]), {"1", "2"})
        self.assertIn("amplitude_vpp", snap["channels"]["1"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
