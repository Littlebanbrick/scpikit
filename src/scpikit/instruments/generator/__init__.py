"""信号发生器。Siglent SDG3000X 系列,指令风格与 RIGOL 不同。"""

from .fake import FakeSdg3162X
from .sdg3162x import Sdg3162X

__all__ = ["FakeSdg3162X", "Sdg3162X"]
