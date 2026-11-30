"""示波器:驱动、假仪器、探针与本型号的指令笔记都在这个目录里。

换一台示波器只需在本目录加一个型号适配器文件,不动其他任何地方。
"""

from .fake import FakeRigolTransport
from .mho954 import RigolMHO, Waveform

__all__ = ["FakeRigolTransport", "RigolMHO", "Waveform"]
