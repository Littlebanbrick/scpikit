"""DP2031 驱动的测试。全部跑在假电源上,不需要硬件。

覆盖两个只有真机才知道的细节:
  * ``:APPLy?`` 的回读里**带通道额定值**(``CH1:32V/3A,0.500,0.1000``),
    所以越界检查用的是设备自己报的能力,而不是写死在代码里的数;
  * ``:OUTPut:STATe?`` 回 ``0``/``1``,不是 ``ON``/``OFF``。
"""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from scpikit.errors import SettingMismatch  # noqa: E402
from scpikit.instruments.psu import Dp2031, FakeDp2031  # noqa: E402


class TestIdentityAndErrors(unittest.TestCase):
    def test_identify(self) -> None:
        with FakeDp2031() as fake:
            ident = Dp2031(fake).identify()
        self.assertEqual(ident.model, "DP2031")

    def test_opc_accepts_plus_sign(self) -> None:
        """真机 ``*OPC?`` 回 ``+1``,带正号。"""
        with FakeDp2031() as fake:
            Dp2031(fake).wait_ready()      # 不抛异常即通过

    def test_drain_errors(self) -> None:
        with FakeDp2031() as fake:
            fake.error_queue = ['-222,"Data out of range"'] * 2
            driver = Dp2031(fake)
            self.assertEqual(len(driver.drain_errors()), 2)
            self.assertEqual(driver.drain_errors(), [])


class TestChannelSettings(unittest.TestCase):
    def test_parses_rating_from_readback(self) -> None:
        """额定值来自设备回读,不是代码里的常数。"""
        with FakeDp2031() as fake:
            driver = Dp2031(fake)
            ch1 = driver.get_channel(1)
            ch3 = driver.get_channel(3)
        self.assertAlmostEqual(float(ch1["rating_voltage"]), 32.0)
        self.assertAlmostEqual(float(ch1["rating_current"]), 3.0)
        self.assertAlmostEqual(float(ch3["rating_voltage"]), 6.0)
        self.assertAlmostEqual(float(ch3["rating_current"]), 5.0)

    def test_set_round_trip(self) -> None:
        with FakeDp2031() as fake:
            state = Dp2031(fake).set_channel(2, voltage=1.5, current=0.25)
        self.assertAlmostEqual(float(state["voltage"]), 1.5, places=6)
        self.assertAlmostEqual(float(state["current"]), 0.25, places=6)

    def test_voltage_only_keeps_current(self) -> None:
        with FakeDp2031() as fake:
            driver = Dp2031(fake)
            driver.set_channel(1, voltage=3.0, current=0.5)
            state = driver.set_channel(1, voltage=1.0)
        self.assertAlmostEqual(float(state["voltage"]), 1.0, places=6)
        self.assertAlmostEqual(float(state["current"]), 0.5, places=6)

    def test_out_of_range_rejected_locally(self) -> None:
        """越界先在本地拦住,给的是设备自己报的额定值。"""
        with FakeDp2031() as fake:
            driver = Dp2031(fake)
            with self.assertRaises(ValueError) as ctx:
                driver.set_channel(1, voltage=40.0)
            self.assertIn("32", str(ctx.exception))
            with self.assertRaises(ValueError):
                driver.set_channel(3, voltage=7.0)     # CH3 只有 6 V

    def test_silent_mismatch_detected(self) -> None:
        """设备接受了指令但没真的改 —— 必须由回读校验发现。"""
        with FakeDp2031(honor_setpoint=False) as fake:
            with self.assertRaises(SettingMismatch):
                Dp2031(fake).set_channel(1, voltage=2.0)

    def test_invalid_channel(self) -> None:
        with FakeDp2031() as fake:
            with self.assertRaises(ValueError):
                Dp2031(fake).get_channel(4)


class TestOutputAndMeasure(unittest.TestCase):
    def test_output_uses_zero_one(self) -> None:
        with FakeDp2031() as fake:
            driver = Dp2031(fake)
            self.assertTrue(driver.set_output(1, True))
            self.assertTrue(driver.get_output(1))
            self.assertFalse(driver.set_output(1, False))
            self.assertFalse(driver.get_output(1))

    def test_measure_fields(self) -> None:
        with FakeDp2031() as fake:
            driver = Dp2031(fake)
            driver.set_channel(1, voltage=0.5, current=0.1)
            driver.set_output(1, True)
            values = driver.measure(1)
        self.assertEqual(set(values), {"voltage", "current", "power"})
        self.assertAlmostEqual(values["voltage"], 0.5, places=6)

    def test_measure_uses_single_commands(self) -> None:
        """链式查询只在示波器上验证过,DP2031 未验证 —— 驱动必须逐条发。

        假电源不支持 ';' 串联,所以这条测试会拦住"偷偷用 query_many"的改动。
        """
        with FakeDp2031() as fake:
            driver = Dp2031(fake)
            driver.measure(1)
            driver.get_protection(1)
            chained = [c for c in fake.commands if ";" in c]
        self.assertEqual(chained, [], f"不应使用链式查询:{chained}")

    def test_safe_off_closes_all(self) -> None:
        with FakeDp2031() as fake:
            driver = Dp2031(fake)
            for ch in (1, 2, 3):
                driver.set_output(ch, True)
            self.assertEqual(driver.safe_off(), [])
            for ch in (1, 2, 3):
                self.assertFalse(driver.get_output(ch))


class TestProtection(unittest.TestCase):
    def test_defaults_are_110_percent(self) -> None:
        with FakeDp2031() as fake:
            protection = Dp2031(fake).get_protection(1)
        self.assertAlmostEqual(protection["ovp"], 35.2, places=2)
        self.assertAlmostEqual(protection["ocp"], 3.3, places=2)

    def test_set_protection(self) -> None:
        with FakeDp2031() as fake:
            driver = Dp2031(fake)
            driver.set_protection(1, ovp=5.0, ocp=0.5)
            protection = driver.get_protection(1)
        self.assertAlmostEqual(protection["ovp"], 5.0, places=3)
        self.assertAlmostEqual(protection["ocp"], 0.5, places=3)

    def test_snapshot_has_physical_fields(self) -> None:
        with FakeDp2031() as fake:
            snap = Dp2031(fake).snapshot(channels=(1,))
        entry = snap["channels"]["1"]
        for key in ("voltage", "current", "output_on", "ovp", "ocp", "rating_voltage"):
            self.assertIn(key, entry)


if __name__ == "__main__":
    unittest.main(verbosity=2)
