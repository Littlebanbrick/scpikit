#!/usr/bin/env python3
"""兼容入口 —— 真正的实现在 ``src/scpikit/instruments/scope/characterize.py``。

    python3 scripts/scope_characterize.py --fake          # 自检,不需要硬件
    python3 scripts/scope_characterize.py --lan 192.168.1.148
    python3 scripts/scope_characterize.py --lan 192.168.1.148 --match --trigger 30
"""

from __future__ import annotations

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from scpikit.instruments.scope.characterize import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
