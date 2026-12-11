"""异常类型。

所有异常都带一条可读的中文说明,因为最终它们会原样进日志,
半夜无人值守时看日志的人(或智能体)只能靠这句话判断发生了什么。
"""

from __future__ import annotations


class AfeLabError(Exception):
    """本项目所有异常的基类。"""


class TransportError(AfeLabError):
    """连接层故障:连不上、被对端断开、协议数据损坏。"""


class TransportTimeout(TransportError):
    """在给定时限内没有收到期望的数据。"""


class InstrumentError(AfeLabError):
    """仪器返回了错误,或拒绝了指令。"""


class SettingMismatch(InstrumentError):
    """回读值与设定值不一致 —— 说明指令被忽略或被其他设置覆盖。

    这是自动化实验里最危险的一类错误:波形看起来完全正常,
    但量程/时基其实不是你以为的那个,于是整批数据不可比。
    """


class InvalidMeasurement(AfeLabError):
    """测量完成但结果不可信(未触发、削顶、信噪比过低)。

    必须显式抛出而不是静默返回数据,否则智能体会学到假信息。
    """


class BenchError(AfeLabError):
    """台架编排层的错误。"""


class ConfigRejected(BenchError):
    """配置不合法。**必须带出合法范围** —— 调用方要据此修正,而不是靠猜。"""

class BudgetExhausted(BenchError):
    """实验预算(trial 数或墙钟时间)用尽。调用方应停止继续发起 trial。"""
