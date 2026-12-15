#!/usr/bin/env python3
"""对已落盘的 CSV 求均值 / 方差 / 峰峰值 —— 流式读,不把整张表读进内存。

为什么单独做这件事:波形已经以全分辨率存成 ``<trial_id>.csv.gz``,
但统计量不在 ``meta.json`` 里(那份 schema 是给智能体和评测模块的契约,
这一版不动它)。需要均值方差时,用这个工具从 CSV 直接算。

实测代价:1000 万点两列的文件,流式统计约 10 s、内存恒定。

用法::

    python3 scripts/waveform_stats.py data/demo                # 整个数据目录
    python3 scripts/waveform_stats.py data/demo/20261215/00001_xxx.csv.gz
    python3 scripts/waveform_stats.py data/demo --json          # 机器可读
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from scpikit.store import channel_stats  # noqa: E402


def find_files(paths: list[str]) -> list[pathlib.Path]:
    found: list[pathlib.Path] = []
    for raw in paths:
        path = pathlib.Path(raw)
        if path.is_dir():
            found.extend(sorted(path.rglob("*.csv.gz")))
            found.extend(sorted(path.rglob("*.csv")))
        elif path.exists():
            found.append(path)
        else:
            print(f"跳过(不存在):{raw}", file=sys.stderr)
    # 同一个 trial 的 .csv 与 .csv.gz 不会同时存在;去掉重复即可
    return sorted(set(found))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="流式计算已落盘波形的均值/方差/峰峰值",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("paths", nargs="+", help="CSV 文件或包含 CSV 的目录")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    p.add_argument("--with-time", action="store_true",
                   help="连 time_s 一起统计(默认跳过:时间列是扫描轴,不是测量量)")
    args = p.parse_args(argv)

    files = find_files(args.paths)
    if not files:
        print("没有找到 CSV 文件", file=sys.stderr)
        return 1

    result: list[dict[str, object]] = []
    for path in files:
        t0 = time.perf_counter()
        stats = channel_stats(path)
        if not args.with_time:
            stats.pop("time_s", None)
        elapsed = time.perf_counter() - t0
        entry = {
            "file": str(path),
            "points": next((s.points for s in stats.values()), 0),
            "seconds": round(elapsed, 3),
            "channels": {name: s.as_dict() for name, s in stats.items()},
        }
        result.append(entry)
        if not args.json:
            points = entry["points"]
            print(f"\n{path}   ({points:,} 点,{elapsed:.2f} s)")
            print(f"  {'通道':6s} {'均值 V':>13s} {'标准差 V':>13s} "
                  f"{'峰峰值 V':>13s} {'AC RMS V':>13s}")
            for name, s in stats.items():
                print(f"  {name:6s} {s.mean:13.6g} {s.std:13.6g} "
                      f"{s.peak_to_peak:13.6g} {s.ac_rms:13.6g}")
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
