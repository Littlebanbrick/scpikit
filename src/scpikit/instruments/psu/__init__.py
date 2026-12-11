"""程控电源。RIGOL DP2000 系列,通道命名 CH1/CH2/CH3,走标准 SCPI。"""

from .fake import FakeDp2031
from .dp2031 import Dp2031

__all__ = ["Dp2031", "FakeDp2031"]
