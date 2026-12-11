"""假仪器保真度:假仪器的应答必须**逐字节**匹配真机实测值。

为什么单独一个文件:这个项目里已经发生过**五次**"假仪器全绿、真机翻车",
根源都一样 —— 假仪器的取值域或回应形式比真机"规整"。比如:

  * 格式字段真机回数字 `1`,假仪器回 `"WORD"`;
  * 通道显示真机回 `1`/`0`,假仪器回 `"ON"`/`"OFF"`;
  * NORMal 模式前导码真机把点数报 `0`,假仪器报真实点数;
  * `:TRIGger:FORCe` 真机不存在(报 -100),假仪器默默接受。

下面每一条 `REAL_*` 常量都是从真机原样抄回来的应答。假仪器若与之不符,说明它在
"教"驱动接受一种真机不接受的行为 —— 这种测试全绿是最危险的信号。
"""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from scpikit.instruments.generator.fake import FakeSdg3162X  # noqa: E402
from scpikit.instruments.psu.fake import FakeDp2031  # noqa: E402
from scpikit.instruments.scope.fake import FakeRigolTransport  # noqa: E402

# ---------------------------------------------------------------- 真机实测应答(原文)
REAL_SCOPE_IDN_PREFIX = "RIGOL TECHNOLOGIES,MHO954"
REAL_SCOPE_FORMAT = "1"                     # 数字编码:1 = WORD
REAL_SCOPE_DISPLAY_ON = "1"
REAL_SCOPE_NORMAL_POINTS = "0"              # NORMal 模式前导码点数报 0
REAL_SCOPE_FORCE_ERROR = '-100,"Command err"'
REAL_SCOPE_NO_ERROR = '0,"No error"'

REAL_GEN_BSWV = (
    "C1:BSWV WVTP,SINE,FRQ,1000HZ,PERI,0.001S,AMP,4V,AMPVRMS,1.41421Vrms,"
    "MAX_OUTPUT_AMP,20V,OFST,0V,DLY,-0S,DIFF_OFST,0V,HLEV,2V,LLEV,-2V,PHSE,0"
)
REAL_GEN_OUTP = "C1OUTP ON,LOAD,HZ,PLRT,NOR"
REAL_GEN_MIN_AMPLITUDE = "0.002V"            # 请求 0.001V 被静默钳位,且不报错
REAL_GEN_UNDEFINED = '-113,"Undefined header;C1:PHAS?"'

REAL_PSU_APPLY_CH1 = "CH1:32V/3A,0.000,0.1000"
REAL_PSU_APPLY_CH3 = "CH3:6V/5A,0.000,0.100"
REAL_PSU_OUTPUT_OFF = "0"
REAL_PSU_OPC = "+1"
REAL_PSU_OVP = "35.200"
REAL_PSU_OCP = "3.300"
REAL_PSU_MISSING_PARAM = '-109,"Missing parameter"'


class TestScopeFakeFidelity(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeRigolTransport(memory_depth=10_000, timebase_scale=1e-3)
        self.addCleanup(self.fake.close)

    def test_idn_shape(self) -> None:
        self.assertTrue(self.fake.query("*IDN?").strip().startswith(REAL_SCOPE_IDN_PREFIX))

    def test_format_query_returns_numeric_code(self) -> None:
        self.assertEqual(self.fake.query(":WAVeform:FORMat?").strip(), REAL_SCOPE_FORMAT)

    def test_display_query_returns_numeric(self) -> None:
        self.assertEqual(
            self.fake.query(":CHANnel1:DISPlay?").strip(), REAL_SCOPE_DISPLAY_ON
        )

    def test_normal_mode_preamble_reports_zero_points(self) -> None:
        self.fake.write(":WAVeform:MODE NORMal")
        points = self.fake.query(":WAVeform:PREamble?").strip().split(",")[2]
        self.assertEqual(points, REAL_SCOPE_NORMAL_POINTS)

    def test_force_trigger_is_rejected(self) -> None:
        self.fake.error_queue.clear()
        self.fake.write(":TRIGger:FORCe")
        self.assertEqual(self.fake.error_queue[0], REAL_SCOPE_FORCE_ERROR)

    def test_single_clears_buffer(self) -> None:
        """真机拿不到触发时会清空缓冲 —— 这是"数据凭空消失"的真凶。"""
        self.fake.write(":SINGle")
        self.assertEqual(self.fake.query(":WAVeform:POINts?").strip(), "0")

    def test_run_restores_data(self) -> None:
        self.fake.write(":SINGle")
        self.fake.write(":RUN")
        self.fake.write(":STOP")
        self.assertGreater(int(self.fake.query(":WAVeform:POINts?").strip()), 0)

    def test_error_queue_empty_format(self) -> None:
        self.assertEqual(self.fake.query(":SYSTem:ERRor?").strip(), REAL_SCOPE_NO_ERROR)


class TestGeneratorFakeFidelity(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeSdg3162X()
        self.addCleanup(self.fake.close)

    def test_bswv_reply_is_byte_identical(self) -> None:
        self.assertEqual(self.fake.query("C1:BSWV?").strip(), REAL_GEN_BSWV)

    def test_outp_reply_is_byte_identical(self) -> None:
        self.assertEqual(self.fake.query("C1:OUTP?").strip(), REAL_GEN_OUTP)

    def test_amplitude_below_minimum_is_clamped_silently(self) -> None:
        """真机把 0.001V 静默改成 0.002V,而且错误队列仍然干净。"""
        self.fake.write("C1:BSWV AMP,0.001V")
        self.assertEqual(self.fake.query("C1:BSWV?").strip().split(",")[7], REAL_GEN_MIN_AMPLITUDE)
        self.assertEqual(self.fake.error_queue, [])

    def test_undefined_query_reports_offending_command(self) -> None:
        with self.assertRaises(Exception):
            self.fake.query("C1:PHAS?")
        self.assertEqual(self.fake.error_queue[0], REAL_GEN_UNDEFINED)


class TestPsuFakeFidelity(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeDp2031()
        self.addCleanup(self.fake.close)

    def test_apply_readback_includes_rating(self) -> None:
        self.assertEqual(self.fake.query(":APPLy? CH1").strip(), REAL_PSU_APPLY_CH1)
        self.assertEqual(self.fake.query(":APPLy? CH3").strip(), REAL_PSU_APPLY_CH3)

    def test_output_state_is_numeric(self) -> None:
        self.assertEqual(self.fake.query(":OUTPut:STATe? CH1").strip(), REAL_PSU_OUTPUT_OFF)

    def test_opc_has_plus_sign(self) -> None:
        self.assertEqual(self.fake.query("*OPC?").strip(), REAL_PSU_OPC)

    def test_protection_defaults_and_precision(self) -> None:
        self.assertEqual(self.fake.query(":OUTPut:OVP:VALue? CH1").strip(), REAL_PSU_OVP)
        self.assertEqual(self.fake.query(":OUTPut:OCP:VALue? CH1").strip(), REAL_PSU_OCP)

    def test_voltage_command_is_rejected_with_109(self) -> None:
        """``:VOLTage CH1,0.5`` 这种写法真机不接受,是 -109 而不是 -113。"""
        self.fake.error_queue.clear()
        self.fake.write(":VOLTage CH1,0.5")
        self.assertEqual(self.fake.error_queue[0], REAL_PSU_MISSING_PARAM)


if __name__ == "__main__":
    unittest.main(verbosity=2)
