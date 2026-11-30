#!/usr/bin/env python3
"""兼容入口 —— 真正的实现在 ``src/scpikit/instruments/scope/probe.py``。

这里保留一份薄包装,好处是不用先 ``pip install`` 就能直接跑::

    python3 scripts/scope_probe.py --fake --capture

装成包之后也可以用 ``scope-probe`` 命令,两者行为完全一致。
"""

from __future__ import annotations

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from scpikit.instruments.scope.probe import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
