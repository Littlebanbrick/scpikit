"""台架体检:三台一次问完,而且是只读的。

最要紧的一条在 ``TestReadOnly``:体检发出的**每一条指令都必须是查询**。
台架上常常有人接着电路板在跑实验,体检不能把别人的实验搅了。
"""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from scpikit.diagnostics import (  # noqa: E402
    bench_health,
    measure_latency,
    probe_generator,
    probe_psu,
    probe_scope,
)
from scpikit.errors import TransportError  # noqa: E402
from scpikit.instruments.generator.fake import FakeSdg3162X  # noqa: E402
from scpikit.instruments.generator.sdg3162x import Sdg3162X  # noqa: E402
from scpikit.instruments.psu.dp2031 import Dp2031  # noqa: E402
from scpikit.instruments.psu.fake import FakeDp2031  # noqa: E402
from scpikit.instruments.scope.fake import FakeRigolTransport  # noqa: E402
from scpikit.instruments.scope.mho954 import RigolMHO  # noqa: E402
from scpikit.transport import BaseTransport  # noqa: E402


class DeadTransport(BaseTransport):
    """链路断了的传输层:查询直接抛错。"""

    def _send(self, data: bytes) -> None:
        raise TransportError("链路断了")

    def _recv(self, timeout: float) -> bytes:
        raise TransportError("链路断了")

    def _close(self) -> None:
        pass


def idle_bench() -> tuple[FakeRigolTransport, FakeSdg3162X, FakeDp2031]:
    """没人用、也没有历史错误的台架(假仪器默认输出是开着的,这里关掉)。"""
    scope_t = FakeRigolTransport()
    gen_t = FakeSdg3162X()
    for channel in (1, 2):
        gen_t.channels[channel]["on"] = False
    return scope_t, gen_t, FakeDp2031()


class TestBenchHealth(unittest.TestCase):
    def test_idle_bench_is_ok_and_not_busy(self) -> None:
        scope_t, gen_t, psu_t = idle_bench()
        report = bench_health(RigolMHO(scope_t), Sdg3162X(gen_t), Dp2031(psu_t))
        self.assertTrue(report.ok, report.problems)
        self.assertFalse(report.busy)
        self.assertEqual([r.role for r in report.instruments], ["scope", "generator", "psu"])
        self.assertEqual(report.problems, [])

    def test_reports_who_is_using_the_bench(self) -> None:
        """有输出开着 = 台架正被占用。这不是故障,但必须说出来。"""
        scope_t, gen_t, psu_t = idle_bench()
        gen_t.channels[1]["on"] = True
        psu_t.channels[2]["on"] = True
        report = bench_health(RigolMHO(scope_t), Sdg3162X(gen_t), Dp2031(psu_t))
        self.assertTrue(report.busy)
        by_role = {r.role: r for r in report.instruments}
        self.assertEqual(by_role["generator"].outputs_on, ["CH1"])
        self.assertEqual(by_role["psu"].outputs_on, ["CH2"])
        self.assertTrue(report.ok)          # 有人在用,不等于仪器有问题

    def test_stale_errors_are_cleared_and_reported(self) -> None:
        """错误队列会累积 —— 体检要把它清掉并说清楚清了几条。"""
        scope_t, gen_t, psu_t = idle_bench()
        scope_t.error_queue.extend(['-113,"Undefined header"', '-200,"Execution error"'])
        report = bench_health(RigolMHO(scope_t), Sdg3162X(gen_t), Dp2031(psu_t))
        scope_report = next(r for r in report.instruments if r.role == "scope")
        self.assertEqual(len(scope_report.stale_errors), 2)
        self.assertEqual(scope_report.stale_errors[-1], '-200,"Execution error"')
        self.assertEqual(scope_t.error_queue, [])      # 清干净了

    def test_readings_carry_the_state_we_need(self) -> None:
        scope_t, gen_t, psu_t = idle_bench()
        scope = probe_scope(RigolMHO(scope_t))
        self.assertIsNotNone(scope.readings["timebase_s_per_div"])
        self.assertIsNotNone(scope.readings["memory_depth"])
        self.assertGreater(scope.readings["sample_rate_hz"], 0)
        self.assertIn("1", scope.readings["channels"])
        generator = probe_generator(Sdg3162X(gen_t))
        self.assertIn("CH1", generator.readings["waveform"])
        psu = probe_psu(Dp2031(psu_t))
        self.assertIn("measured", psu.readings["channels"]["CH1"])

    def test_one_dead_instrument_does_not_hide_the_others(self) -> None:
        """体检要把"哪台出问题"说清楚,而不是遇到第一个错误就退出。"""
        _, gen_t, psu_t = idle_bench()
        report = bench_health(RigolMHO(DeadTransport()), Sdg3162X(gen_t), Dp2031(psu_t))
        self.assertFalse(report.ok)
        by_role = {r.role: r for r in report.instruments}
        self.assertFalse(by_role["scope"].ok)
        self.assertIn("TransportError", by_role["scope"].problems[0])
        self.assertTrue(by_role["generator"].ok)       # 另外两台照查
        self.assertTrue(by_role["psu"].ok)

    def test_missing_instrument_is_reported(self) -> None:
        scope_t, gen_t, _ = idle_bench()
        report = bench_health(RigolMHO(scope_t), Sdg3162X(gen_t), None, missing=["psu"])
        self.assertFalse(report.ok)
        self.assertTrue(any("电源" in p for p in report.problems))

    def test_latency_is_measured(self) -> None:
        scope_t, _, _ = idle_bench()
        latency = measure_latency(RigolMHO(scope_t))
        self.assertIsNotNone(latency)
        assert latency is not None
        self.assertGreaterEqual(latency, 0.0)

    def test_latency_returns_none_when_link_is_dead(self) -> None:
        self.assertIsNone(measure_latency(RigolMHO(DeadTransport())))


class TestReadOnly(unittest.TestCase):
    """体检必须只读:发出的每一条指令都得是查询。"""

    def _commands(self, transport: BaseTransport) -> list[str]:
        return list(getattr(transport, "commands", []))

    @staticmethod
    def _writes(commands: list[str]) -> list[str]:
        """挑出设置指令:查询的"?"在指令头上(``:APPLy? CH1`` 的 ? 不在末尾)。"""
        return [c for c in commands if not c.split()[0].endswith("?")]

    def test_every_command_is_a_query(self) -> None:
        scope_t, gen_t, psu_t = idle_bench()
        bench_health(RigolMHO(scope_t), Sdg3162X(gen_t), Dp2031(psu_t))
        for name, transport in (("示波器", scope_t), ("发生器", gen_t), ("电源", psu_t)):
            commands = self._commands(transport)
            self.assertTrue(commands, f"{name}一条指令都没发?")
            self.assertEqual(self._writes(commands), [], f"{name}发了设置指令")

    def test_detector_would_catch_a_write(self) -> None:
        """反证:真发了设置指令时,上面那条判据必须抓得到 —— 否则它是空的。"""
        gen_t = FakeSdg3162X()
        Sdg3162X(gen_t).set_output(1, False)
        self.assertTrue(self._writes(self._commands(gen_t)))

    def test_outputs_are_untouched(self) -> None:
        """体检前后输出状态必须一致 —— 哪怕原来开着,也不许关。"""
        scope_t, gen_t, psu_t = idle_bench()
        gen_t.channels[1]["on"] = True
        psu_t.channels[1]["on"] = True
        bench_health(RigolMHO(scope_t), Sdg3162X(gen_t), Dp2031(psu_t))
        self.assertTrue(gen_t.channels[1]["on"])
        self.assertTrue(psu_t.channels[1]["on"])

    def test_scope_settings_are_untouched(self) -> None:
        scope_t, gen_t, psu_t = idle_bench()
        bench_health(RigolMHO(scope_t), Sdg3162X(gen_t), Dp2031(psu_t))
        self.assertEqual(scope_t.channels[1]["scale"], 0.5)
        self.assertEqual(scope_t.timebase["scale"], 1e-3)
        self.assertEqual(scope_t.acquire["mdepth"], 100_000)


if __name__ == "__main__":
    unittest.main()
