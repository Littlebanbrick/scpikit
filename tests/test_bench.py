"""编排层测试:配置校验、trial 原子性、预算、安全收尾。

重点在"契约":不合法的配置必须被拦住并给出合法范围;硬件参数只记录不执行;
无论成败都关掉输出。
"""

from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from scpikit.bench import (  # noqa: E402
    Acquisition,
    Bench,
    Bias,
    Budget,
    Stimulus,
    TrialConfig,
    timebase_for,
    validate,
)
from scpikit.errors import BudgetExhausted, ConfigRejected  # noqa: E402
from scpikit.instruments.generator.fake import FakeSdg3162X  # noqa: E402
from scpikit.instruments.generator.sdg3162x import Sdg3162X  # noqa: E402
from scpikit.instruments.psu.dp2031 import Dp2031  # noqa: E402
from scpikit.instruments.psu.fake import FakeDp2031  # noqa: E402
from scpikit.instruments.scope.fake import FakeRigolTransport  # noqa: E402
from scpikit.instruments.scope.mho954 import RigolMHO  # noqa: E402
from scpikit.store import WaveformStore  # noqa: E402


def make_bench(tmp=None, *, max_trials=None, save_waveforms="auto"):
    scope_fake = FakeRigolTransport(
        memory_depth=10_000, timebase_scale=1e-3, channel_scale=0.2,
        signal_freq=1_000.0, amplitude_v=0.1,
    )
    gen_fake = FakeSdg3162X()
    psu_fake = FakeDp2031()
    store = WaveformStore(tmp) if tmp else None
    bench = Bench(
        RigolMHO(scope_fake), Sdg3162X(gen_fake), Dp2031(psu_fake), store,
        budget=Budget(max_trials=max_trials), save_waveforms=save_waveforms,
    )
    return bench, scope_fake, gen_fake, psu_fake


def simple_config(**overrides) -> TrialConfig:
    base = dict(stimulus=Stimulus(freq_hz=1_000.0, amplitude_vpp=0.2))
    base.update(overrides)
    return TrialConfig(**base)


class TestValidation(unittest.TestCase):
    """配置校验必须在代码里,不能靠文档约定。"""

    def test_accepts_valid_config(self) -> None:
        validate(simple_config())

    def test_rejects_frequency_out_of_range(self) -> None:
        with self.assertRaises(ConfigRejected) as ctx:
            validate(simple_config(stimulus=Stimulus(freq_hz=1e9, amplitude_vpp=1)))
        self.assertIn("freq_hz", str(ctx.exception))
        self.assertIn("合法范围", str(ctx.exception))

    def test_rejects_amplitude_out_of_range(self) -> None:
        with self.assertRaises(ConfigRejected):
            validate(simple_config(stimulus=Stimulus(freq_hz=1e3, amplitude_vpp=1e-4)))

    def test_rejects_same_input_output_channel(self) -> None:
        with self.assertRaises(ConfigRejected):
            validate(simple_config(acquisition=Acquisition(channels=(1, 1))))

    def test_rejects_bad_channel_count(self) -> None:
        with self.assertRaises(ConfigRejected):
            validate(simple_config(acquisition=Acquisition(channels=(1, 2, 3))))  # type: ignore[arg-type]

    def test_rejects_zero_current_limit(self) -> None:
        """限流是保护手段,设成 0 等于没有保护。"""
        with self.assertRaises(ConfigRejected):
            validate(simple_config(bias=Bias(channel=1, voltage=1.0, current=0.0)))

    def test_rejects_bad_bias_channel(self) -> None:
        with self.assertRaises(ConfigRejected):
            validate(simple_config(bias=Bias(channel=4, voltage=1.0, current=0.1)))

    def test_config_space_matches_validation(self) -> None:
        """能力描述与校验用同一份常量,不会出现"说能改却被拒"。"""
        bench, *_ = make_bench()
        space = bench.config_space()
        low = space["stimulus"]["freq_hz"]["min"]
        high = space["stimulus"]["freq_hz"]["max"]
        validate(simple_config(stimulus=Stimulus(freq_hz=low, amplitude_vpp=0.002)))
        validate(simple_config(stimulus=Stimulus(freq_hz=high, amplitude_vpp=20.0)))
        with self.assertRaises(ConfigRejected):
            validate(simple_config(stimulus=Stimulus(freq_hz=high * 1.1, amplitude_vpp=1)))

    def test_rejects_depth_and_timebase_that_break_sample_rate(self) -> None:
        """深度、时基、采样率三者只有两个自由度:超上限的组合要当场拒。

        25 Mpts 配 1 kHz 的默认时基(1 ms/div)会算出 2.5 GSa/s,
        超过双通道 2 GSa/s —— 仪器只能悄悄舍一个,配置与数据就对不上了。
        """
        with self.assertRaises(ConfigRejected) as ctx:
            validate(simple_config(acquisition=Acquisition(
                memory_depth=25_000_000, timebase=1e-3)))
        message = str(ctx.exception)
        self.assertIn("2.5 GSa/s", message)
        self.assertIn("时基", message)     # 要给出可执行的修法,不只是拒绝

    def test_timebase_auto_respects_sample_rate_limit(self) -> None:
        """不指定时基时,自动选择要同时满足"装得下周期"和"不超采样率"。"""
        self.assertEqual(timebase_for(1_000.0, 25_000_000), 2e-3)   # 1.25 ms 向上吸附
        self.assertEqual(timebase_for(1_000.0, 100_000), 1e-3)      # 窗口约束为主
        self.assertEqual(timebase_for(1_000.0, 10_000), 1e-3)
        # 显式指定时只做吸附,不做这条计算
        self.assertEqual(timebase_for(1_000.0, 25_000_000, 1e-3), 1e-3)


class TestRunTrial(unittest.TestCase):
    def test_records_config_verbatim(self) -> None:
        """硬件参数本层不执行,但必须原样记录 —— 配置与测量要能对上账。"""
        with tempfile.TemporaryDirectory() as tmp:
            bench, *_ = make_bench(tmp)
            record = bench.run_trial(
                simple_config(hardware={"gain_code": 4, "filter_code": 2})
            )
            self.assertEqual(record.config["hardware"], {"gain_code": 4, "filter_code": 2})

    def test_hardware_fields_never_become_scpi(self) -> None:
        """调用方给的硬件字段不能出现在任何发给仪器的指令里。"""
        bench, _, gen_fake, _ = make_bench()
        bench.run_trial(simple_config(hardware={"gain_code": 4}))
        joined = " ".join(gen_fake.commands).upper()
        self.assertNotIn("GAIN_CODE", joined)

    def test_record_has_features_and_timings(self) -> None:
        bench, *_ = make_bench()
        record = bench.run_trial(simple_config())
        self.assertIn("gain", record.features)
        self.assertIn("timings", record.features)
        self.assertTrue(record.valid, record.invalid_reason)

    def test_outputs_off_after_trial(self) -> None:
        bench, _, gen_fake, psu_fake = make_bench()
        bench.run_trial(
            simple_config(bias=Bias(channel=1, voltage=3.3, current=0.1))
        )
        self.assertFalse(gen_fake.channels[1]["on"], "发生器输出应已关闭")
        self.assertFalse(psu_fake.channels[1]["on"], "电源输出应已关闭")

    def test_instrument_snapshot_saved(self) -> None:
        bench, *_ = make_bench()
        record = bench.run_trial(simple_config())
        self.assertIn("scope", record.instrument)
        self.assertIn("generator", record.instrument)
        self.assertIn("psu", record.instrument)


class TestBudget(unittest.TestCase):
    def test_stops_after_max_trials(self) -> None:
        bench, *_ = make_bench(max_trials=2)
        bench.run_trial(simple_config())
        bench.run_trial(simple_config())
        with self.assertRaises(BudgetExhausted):
            bench.run_trial(simple_config())

    def test_rejected_config_does_not_consume_budget(self) -> None:
        """配置不合法就不该占用实验预算 —— 它没有真的做过一次。"""
        bench, *_ = make_bench(max_trials=1)
        for _ in range(3):
            with self.assertRaises(ConfigRejected):
                bench.run_trial(simple_config(stimulus=Stimulus(freq_hz=1e9, amplitude_vpp=1)))
        bench.run_trial(simple_config())        # 预算应该还在

    def test_wallclock_budget(self) -> None:
        budget = Budget(max_wallclock_s=0.0)
        self.assertTrue(budget.exhausted())


class TestWaveformSaving(unittest.TestCase):
    def test_never(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bench, *_ = make_bench(tmp, save_waveforms="never")
            record = bench.run_trial(simple_config())
            self.assertEqual(record.files, {})
            rows = bench.store.iter_manifest()
            self.assertEqual(len(rows), 1, "即使不存波形,manifest 也要有一条")

    def test_always(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bench, *_ = make_bench(tmp, save_waveforms="always")
            record = bench.run_trial(simple_config())
            self.assertIn("waveform", record.files)

    def test_auto_saves_first_trial(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bench, *_ = make_bench(tmp, save_waveforms="auto")
            first = bench.run_trial(simple_config())
            second = bench.run_trial(simple_config())
            self.assertIn("waveform", first.files, "首个 trial 必定保留波形")
            self.assertEqual(second.files, {}, "auto 模式下有效 trial 默认不留波形")


class TestMirrorStimulus(unittest.TestCase):
    """自环验证:同一激励同时送两路,增益应≈1.000。"""

    def test_mirror_sets_both_generator_channels(self) -> None:
        bench, _, gen_fake, _ = make_bench()
        record = bench.run_trial(
            simple_config(stimulus=Stimulus(freq_hz=1_000, amplitude_vpp=0.2, mirror_channel=2))
        )
        applied = record.instrument["applied"]["generator"]["channels"]
        for ch in ("1", "2"):
            self.assertTrue(applied[ch]["on"], f"CH{ch} 输出应已打开")
            self.assertAlmostEqual(float(applied[ch]["amplitude_vpp"]), 0.2, places=6)

    def test_mirror_recorded_in_config(self) -> None:
        bench, *_ = make_bench()
        record = bench.run_trial(
            simple_config(stimulus=Stimulus(freq_hz=1_000, amplitude_vpp=0.2, mirror_channel=2))
        )
        self.assertEqual(record.config["stimulus"]["mirror_channel"], 2)

    def test_mirror_same_as_channel_rejected(self) -> None:
        with self.assertRaises(ConfigRejected):
            validate(simple_config(stimulus=Stimulus(freq_hz=1_000, amplitude_vpp=1, mirror_channel=1)))

    def test_mirror_out_of_range_channel_rejected(self) -> None:
        with self.assertRaises(ConfigRejected):
            validate(simple_config(stimulus=Stimulus(freq_hz=1_000, amplitude_vpp=1, mirror_channel=3)))

    def test_no_mirror_does_not_touch_second_channel(self) -> None:
        """未指定 mirror 时,连 CH2 都不该被查询 —— 快照要按需作用域。

        这不只是省时间:全量快照一次要几十条查询,在 30 ms/查询的链路上接近 1 秒。
        """
        bench, *_ = make_bench()
        record = bench.run_trial(simple_config())
        applied = record.instrument["applied"]["generator"]["channels"]
        self.assertIn("1", applied)
        self.assertNotIn("2", applied, "未指定 mirror 时不应查询 CH2")

    def test_snapshot_is_scoped_to_used_channels(self) -> None:
        """电源只加了 CH1 偏置时,不该去查 CH2/CH3。"""
        bench, *_ = make_bench()
        record = bench.run_trial(simple_config(bias=Bias(channel=1, voltage=1.0, current=0.1)))
        applied = record.instrument["applied"]["psu"]["channels"]
        self.assertEqual(set(applied), {"1"})


class TestReuseScopeConfiguration(unittest.TestCase):
    """连续 trial 的设置往往相同,重配一次约 900 ms —— 但直接跳过不安全。

    做法是"先回读校验、符合才跳过":代价约 6 次查询(约重配的 1/5),
    而任何一项不符都会老实重配。
    """

    def test_second_trial_skips_reconfiguration(self) -> None:
        bench, *_ = make_bench()
        first = bench.run_trial(simple_config())
        second = bench.run_trial(simple_config())
        self.assertEqual(first.features["timings"]["scope_reconfigured"], 1.0)
        self.assertEqual(second.features["timings"]["scope_reconfigured"], 0.0)

    def test_changed_configuration_reconfigures(self) -> None:
        bench, *_ = make_bench()
        bench.run_trial(simple_config())
        other = bench.run_trial(
            simple_config(acquisition=Acquisition(memory_depth=100_000))
        )
        self.assertEqual(other.features["timings"]["scope_reconfigured"], 1.0)

    def test_external_change_forces_reconfiguration(self) -> None:
        """仪器被外部改过时必须重配,不能盲目复用。"""
        bench, scope_fake, *_ = make_bench()
        bench.run_trial(simple_config())
        scope_fake.channels[1]["scale"] = 1.0        # 模拟有人在前板上改了档位
        record = bench.run_trial(simple_config())
        self.assertEqual(record.features["timings"]["scope_reconfigured"], 1.0)
        self.assertAlmostEqual(float(scope_fake.channels[1]["scale"]), 0.05, places=6)

    def test_disabled_channel_detected(self) -> None:
        bench, scope_fake, *_ = make_bench()
        bench.run_trial(simple_config())
        scope_fake.channels[2]["display"] = "OFF"
        record = bench.run_trial(simple_config())
        self.assertEqual(record.features["timings"]["scope_reconfigured"], 1.0)

    def test_force_option_always_reconfigures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scope_fake = FakeRigolTransport(
                memory_depth=10_000, timebase_scale=1e-3, channel_scale=0.2,
                signal_freq=1_000.0, amplitude_v=0.1,
            )
            bench = Bench(
                RigolMHO(scope_fake), Sdg3162X(FakeSdg3162X()),
                reconfigure_every_trial=True,
            )
            bench.run_trial(simple_config())
            again = bench.run_trial(simple_config())
            self.assertEqual(again.features["timings"]["scope_reconfigured"], 1.0)


class TestApplyConfig(unittest.TestCase):
    """只改参数不测量的入口 —— 调试或与硬件联调时用。"""

    def test_applies_without_measuring(self) -> None:
        bench, scope_fake, gen_fake, psu_fake = make_bench()
        before_commands = len(scope_fake.commands)
        result = bench.apply_config(
            simple_config(bias=Bias(channel=1, voltage=3.3, current=0.1))
        )
        # 设下去了
        # 假发生器内部用的键名是 amp(不是快照里的 amplitude_vpp)
        self.assertAlmostEqual(float(gen_fake.channels[1]["amp"]), 0.2, places=6)
        self.assertTrue(psu_fake.channels[1]["on"])
        # 没测量:没有读波形的动作
        reads = [c for c in scope_fake.commands[before_commands:] if ":WAVeform:DATA?" in c]
        self.assertEqual(reads, [], "apply_config 不应读取波形")
        self.assertIn("applied", result)
        self.assertNotIn("features", result)

    def test_validation_still_applies(self) -> None:
        bench, *_ = make_bench()
        with self.assertRaises(ConfigRejected):
            bench.apply_config(simple_config(stimulus=Stimulus(freq_hz=1e9, amplitude_vpp=1)))

    def test_outputs_off_when_disabled(self) -> None:
        bench, _, gen_fake, psu_fake = make_bench()
        bench.apply_config(
            simple_config(bias=Bias(channel=1, voltage=1.0, current=0.1)),
            enable_output=False,
        )
        self.assertFalse(gen_fake.channels[1]["on"])
        self.assertFalse(psu_fake.channels[1]["on"])


if __name__ == "__main__":



    unittest.main(verbosity=2)
