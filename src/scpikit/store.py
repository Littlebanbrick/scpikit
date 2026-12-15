"""数据落盘:CSV.gz + manifest.jsonl。

为什么是 CSV 而不是 Excel:单次采集可能上百万行,Excel 有行数上限,
而且二进制格式不方便用 grep / git 之外的任何工具查看。会议纪要里
"采用 CSV 替代 Excel"这条,在代码里就落在这里。

为什么还要 gzip:百万行文本约 15 MB,压缩后约 3 MB。一晚几千次
实验乘以 15 MB 会把硬盘吃光,这不是理论问题。

为什么要 manifest:回放和复核永远先查索引,而不是去遍历目录。
CSV 是证据,manifest 是目录。
"""

from __future__ import annotations

import gzip
import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .waveform import Waveform

MANIFEST_NAME = "manifest.jsonl"


@dataclass
class TrialRecord:
    """一次实验(一个 trial)的完整记录。

    这个 schema 就是软件与数据模块对外交付的"契约":智能体读它,
    评测模块统计它,报告引用它。字段改动必须同步给相关模块。
    """

    exp_id: str
    trial_id: str
    index: int
    started_at: str
    ended_at: str = ""
    duration_s: float = 0.0

    # 本次施加的配置(增益档、滤波档、偏置…),由bench层填入
    config: dict[str, object] = field(default_factory=dict)
    # 仪器状态快照(时基、档位、固件、序列号…)
    instrument: dict[str, object] = field(default_factory=dict)
    # 特征提取结果(增益、带宽、噪声、失真…)
    features: dict[str, object] = field(default_factory=dict)
    # 有效性
    valid: bool = True
    invalid_reason: str = ""
    # 落盘文件(相对 store 根的路径)
    files: dict[str, str] = field(default_factory=dict)
    # 备注,给人和智能体看的自由文本
    note: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)


class WaveformStore:
    """实验数据仓库。

    目录结构::

        <root>/
            manifest.jsonl                      所有 trial 的索引(追加写)
            <exp_id>/<trial_id>.csv.gz          波形数据
            <exp_id>/<trial_id>.meta.json       单 trial 的完整元数据
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ 写入
    def save_trial(
        self,
        record: TrialRecord,
        waveforms: dict[int, Waveform] | None = None,
        *,
        compress: bool = True,
        precision: int = 9,
    ) -> dict[str, str]:
        """保存一个 trial,返回落盘文件路径表(相对 store 根)。"""
        exp_dir = self.root / record.exp_id
        exp_dir.mkdir(parents=True, exist_ok=True)

        paths: dict[str, str] = {}
        if waveforms:
            name = f"{record.trial_id}.csv.gz" if compress else f"{record.trial_id}.csv"
            self._write_csv(exp_dir / name, waveforms, record,
                            compress=compress, precision=precision)
            paths["waveform"] = str((exp_dir / name).relative_to(self.root))

        meta_name = f"{record.trial_id}.meta.json"
        (exp_dir / meta_name).write_text(record.to_json(), encoding="utf-8")
        paths["meta"] = str((exp_dir / meta_name).relative_to(self.root))

        record.files.update(paths)
        self.append_manifest(record)
        return paths

    def _write_csv(
        self,
        path: Path,
        waveforms: dict[int, Waveform],
        record: TrialRecord,
        *,
        compress: bool,
        precision: int,
    ) -> None:
        channels = sorted(waveforms)
        lengths = {ch: waveforms[ch].points for ch in channels}
        if len(set(lengths.values())) != 1:
            raise ValueError(
                f"各通道点数不一致({lengths}),无法写进同一张表。"
                "同一台示波器的多通道读数应当等长,不一致说明采集有问题。"
            )
        n = next(iter(lengths.values()))
        time_axis = waveforms[channels[0]].time

        header = [
            f"# exp_id: {record.exp_id}",
            f"# trial_id: {record.trial_id}",
            f"# started_at: {record.started_at}",
            f"# sample_rate_hz: {waveforms[channels[0]].sample_rate:.12g}",
            f"# points: {n}",
            f"# channels: {','.join(f'ch{ch}' for ch in channels)}",
            f"# valid: {record.valid}",
        ]
        if record.config:
            header.append(f"# config_json: {json.dumps(record.config, ensure_ascii=False, sort_keys=True)}")
        if record.invalid_reason:
            header.append(f"# invalid_reason: {record.invalid_reason}")

        columns = ", ".join(f"ch{ch}_v" for ch in channels)
        formatter = "{:." + str(precision) + "e}"

        opener = gzip.open if compress else open
        with opener(path, "wt", encoding="utf-8", newline="\n") as handle:  # type: ignore[operator]
            for line in header:
                handle.write(line + "\n")
            handle.write("time_s, " + columns + "\n")
            series = [waveforms[ch].volts for ch in channels]
            for i in range(n):
                row = [formatter.format(time_axis[i])]
                row.extend(formatter.format(values[i]) for values in series)
                handle.write(", ".join(row) + "\n")

    def append_manifest(self, record: TrialRecord) -> None:
        """追加一行索引。立即 flush,保证进程被杀也不丢已完成的记录。"""
        with open(self.root / MANIFEST_NAME, "a", encoding="utf-8") as handle:
            handle.write(record.to_json() + "\n")
            handle.flush()

    # ------------------------------------------------------------------ 读取
    def iter_manifest(self) -> list[dict[str, object]]:
        path = self.root / MANIFEST_NAME
        if not path.exists():
            return []
        rows: list[dict[str, object]] = []
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line:
                    rows.append(json.loads(line))
        return rows

    def load_meta(self, exp_id: str, trial_id: str) -> dict[str, object]:
        path = self.root / exp_id / f"{trial_id}.meta.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def read_csv(self, exp_id: str, trial_id: str) -> dict[str, object]:
        """读回一个 trial 的波形,返回 ``{'time': [...], 'ch1': [...], ...}``。

        这就是"回放实验"的底层能力:不依赖任何仪器,只靠文件。
        """
        base = self.root / exp_id
        for name in (f"{trial_id}.csv.gz", f"{trial_id}.csv"):
            path = base / name
            if path.exists():
                break
        else:
            raise FileNotFoundError(f"找不到 trial {exp_id}/{trial_id} 的波形文件")

        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", encoding="utf-8") as handle:  # type: ignore[operator]
            lines = [ln.rstrip("\n") for ln in handle]

        meta: dict[str, str] = {}
        rows: list[str] = []
        for line in lines:
            if line.startswith("#"):
                key, _, value = line[1:].partition(":")
                meta[key.strip()] = value.strip()
                continue
            if line.strip():
                rows.append(line)

        columns = [c.strip() for c in rows[0].split(",")]
        data: dict[str, list[float]] = {c: [] for c in columns}
        for row in rows[1:]:
            values = row.split(",")
            for name, value in zip(columns, values):
                data[name].append(float(value))
        data["_meta"] = meta  # type: ignore[assignment]
        return data


# --------------------------------------------------------------------- 统计
@dataclass
class ChannelStats:
    """一条通道的统计量:均值、方差、峰峰值。

    ``ac_rms`` 是去掉直流分量之后的 RMS —— 对"信号幅度"这类问题,
    它是一个比峰峰值抗噪的读数。
    """

    channel: str
    points: int
    mean: float
    std: float
    minimum: float
    maximum: float
    peak_to_peak: float
    rms: float
    ac_rms: float

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def channel_stats(path: str | Path) -> dict[str, ChannelStats]:
    """**流式**统计一个 CSV 文件里每条通道的均值/方差/峰峰值。

    为什么不用 ``read_csv()``:那个函数把整张表读进 Python 列表,
    2500 万点 × 3 列在内存里是几个 GB。这里逐行读、边读边算
    (Welford 递推),内存与点数无关,几千万点的文件也能过。

    统计量写进 ``meta.json`` 之外的地方,是为了不改那份 schema ——
    它已经是和智能体、评测两个模块约定的契约。
    """
    opener = gzip.open if str(path).endswith(".gz") else open
    columns: list[str] = []
    # Welford: count / mean / M2,每个通道一份
    state: dict[str, list[float]] = {}
    minima: dict[str, float] = {}
    maxima: dict[str, float] = {}
    sum_squares: dict[str, float] = {}

    with opener(path, "rt", encoding="utf-8") as handle:  # type: ignore[operator]
        for line in handle:
            if line.startswith("#") or not line.strip():
                continue
            parts = line.rstrip("\n").split(",")
            if not columns:
                columns = [c.strip() for c in parts]
                state = {c: [0.0, 0.0, 0.0] for c in columns}
                minima = {c: float("inf") for c in columns}
                maxima = {c: float("-inf") for c in columns}
                sum_squares = {c: 0.0 for c in columns}
                continue
            for name, raw in zip(columns, parts):
                value = float(raw)
                state[name][0] += 1
                delta = value - state[name][1]
                state[name][1] += delta / state[name][0]
                state[name][2] += delta * (value - state[name][1])
                sum_squares[name] += value * value
                if value < minima[name]:
                    minima[name] = value
                if value > maxima[name]:
                    maxima[name] = value

    out: dict[str, ChannelStats] = {}
    for name in columns:
        count, mean, m2 = state[name]
        if count <= 0:
            continue
        std = (m2 / count) ** 0.5
        rms = (sum_squares[name] / count) ** 0.5
        out[name] = ChannelStats(
            channel=name,
            points=int(count),
            mean=mean,
            std=std,
            minimum=minima[name],
            maximum=maxima[name],
            peak_to_peak=maxima[name] - minima[name],
            rms=rms,
            ac_rms=(max(rms * rms - mean * mean, 0.0)) ** 0.5,
        )
    return out


# --------------------------------------------------------------------- 便捷函数
def new_trial(exp_id: str, index: int, config: dict[str, object] | None = None) -> TrialRecord:
    """开一个新的 trial 记录,自动生成 trial_id 与开始时间。"""
    stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime())
    return TrialRecord(
        exp_id=exp_id,
        trial_id=f"{index:05d}_{stamp}",
        index=index,
        started_at=stamp,
        config=dict(config or {}),
    )
