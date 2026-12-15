#!/usr/bin/env python3
"""传输 profiling:25 Mpts 的几十秒到底花在哪。

问题来自现场:学长跑了一个 25 Mpts 的 trial,整条数据链路约 90 s ——
其中"示波器写自己硬盘"约 55 s、"局域网回传"约 35 s。要判断两条优化路线
(物理直连 / 驱动里改),得先把这 90 s 拆开量,不能靠猜。

**核心问题:35 s 是带宽,还是往返次数?**

已知驱动现在按 ``DEFAULT_CHUNK_POINTS = 100_000`` 分块读:25 Mpts 要
250 块/通道 × 2 = 500 块,每块 3 条指令(:STARt、:STOP、:DATA?)。若每块
固定开销 ~70 ms,500 块就是 35 s —— 那说明瓶颈是**往返次数**,放大分块就能
砍掉,换线一点用都没有。

所以这个脚本量五件事:

1. **指令往返延迟** —— 所有估算的分母(现量,不引用旧数字)。
2. **首触延迟** —— 采集就绪后读 1 000 点要多久。若它就要几十秒,
   那 55 s 是一次性的仪器内部暂存,与链路无关;若很快,55 s 另有出处。
3. **分块扫描** —— 同一窗口用 100k/250k/500k/1M/2M 分块读,拟合出
   ``每块固定开销 a`` 与 ``有效带宽 BW``。
4. **全量对照** —— 25 Mpts 双通道:现状 100k 分块 vs 最优分块。
5. **文件路径(:SAVE:)** —— ``:SAVE:MEMory:WAVeform`` 让示波器自己把整条
   内存波形写成文件要多久;顺带探 ``:SAVe:SMB:*`` 是否被这台固件接受。

默认**不碰发生器与电源**(台架上可能还接着电路板):只配示波器、只读数据。
要带激励加 ``--with-stimulus``;脚本结束会尽力把示波器恢复到进去时的设置。

用法::

    python3 scripts/transfer_probe.py                 # 全套,约 3 分钟
    python3 scripts/transfer_probe.py --quick         # 跳过全量 25M 对照
    python3 scripts/transfer_probe.py --scope 192.168.1.148 --chunks 100000,1000000

产出:``data/profile/transfer_profile_<时间>.txt`` 与同名 ``.json``。
"""

from __future__ import annotations

import argparse
import json
import pathlib
import socket
import statistics
import sys
import time
from dataclasses import asdict, dataclass, field

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from scpikit.bench import timebase_for  # noqa: E402
from scpikit.discover import resolve_bench  # noqa: E402
from scpikit.errors import AfeLabError  # noqa: E402
from scpikit.instruments.generator.sdg3162x import Sdg3162X  # noqa: E402
from scpikit.instruments.scope.mho954 import RigolMHO, snap_memory_depth  # noqa: E402
from scpikit.transport import TcpTransport  # noqa: E402

SAVE_TIMEOUT_S = 300.0          # :SAVE: 是仪器内部写盘,给足时间
FIRST_TOUCH_TIMEOUT_S = 180.0   # 首触可能是那 55 s


# --------------------------------------------------------------------- 数据
@dataclass
class BlockTiming:
    seconds: float
    points: int


@dataclass
class ReadResult:
    """一次范围内的分块读取记录。"""

    label: str
    channel: int
    start: int
    stop: int
    chunk_points: int
    blocks: list[BlockTiming] = field(default_factory=list)
    error: str = ""
    preamble_s: float = 0.0
    #: 前导码里的真实采样间隔(秒/点)。存储深度 ÷ 窗口 应该等于它的倒数。
    x_increment: float = 0.0

    @property
    def points_expected(self) -> int:
        return self.stop - self.start + 1

    @property
    def points_read(self) -> int:
        return sum(b.points for b in self.blocks)

    @property
    def total_s(self) -> float:
        return sum(b.seconds for b in self.blocks)

    @property
    def megabytes(self) -> float:
        return self.points_read * 2 / 1e6          # WORD: 2 字节/点

    @property
    def mb_per_s(self) -> float:
        return self.megabytes / self.total_s if self.total_s > 0 else 0.0

    @property
    def block_times(self) -> list[float]:
        return [b.seconds for b in self.blocks]

    def as_dict(self) -> dict[str, object]:
        data = asdict(self)
        data.update({
            "points_expected": self.points_expected,
            "points_read": self.points_read,
            "total_s": round(self.total_s, 4),
            "megabytes": round(self.megabytes, 3),
            "mb_per_s": round(self.mb_per_s, 3),
            "block_median_s": round(statistics.median(self.block_times), 4)
            if self.blocks else None,
            "block_max_s": round(max(self.block_times), 4) if self.blocks else None,
            "points_ok": self.points_read == self.points_expected,
        })
        data.pop("blocks", None)
        return data


# ------------------------------------------------------------------ 基础测量
def local_address_for(host: str, port: int) -> str:
    """本机走到这台仪器会从哪个地址出去 —— 用来给这份报告打链路标签。

    笔记本是 WiFi(10.192.x)、学长那台是有线(192.168.1.x):两边各跑一次,
    同一套仪器、同一套分块、不同的最后一跳,才是"哪种物理连接更好"的对照。
    """
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.settimeout(1.0)
            probe.connect((host, port))          # UDP 不发包,只取路由选择
            return probe.getsockname()[0]
        finally:
            probe.close()
    except OSError:
        return ""


def header(title: str) -> None:
    print()
    print("=" * 72)
    print(title)
    print("=" * 72)


def link_latency(scope: RigolMHO, n: int = 10) -> dict[str, float | None]:
    """指令往返延迟中位数。所有"往返开销"的估算都以它为分母。"""
    samples_idn: list[float] = []
    samples_short: list[float] = []
    for _ in range(n):
        t0 = time.perf_counter()
        scope.t.query("*IDN?", timeout=5.0)
        samples_idn.append((time.perf_counter() - t0) * 1000.0)
    for _ in range(n):
        t0 = time.perf_counter()
        scope.t.query(":ACQuire:MDEPth?", timeout=5.0)
        samples_short.append((time.perf_counter() - t0) * 1000.0)
    return {
        "idn_median_ms": round(statistics.median(samples_idn), 2),
        "idn_max_ms": round(max(samples_idn), 2),
        "short_query_median_ms": round(statistics.median(samples_short), 2),
        "short_query_max_ms": round(max(samples_short), 2),
        "samples": n,
    }


def acquire_once(scope: RigolMHO, settle_s: float) -> dict[str, object]:
    """让内存里有一整条记录:``:RUN`` → 等一会儿 → ``:STOP``。"""
    scope.t.write(":RUN")
    time.sleep(settle_s)
    scope.t.write(":STOP")
    time.sleep(0.2)
    depth = int(float(scope.t.query(":ACQuire:MDEPth?", timeout=10.0)))
    status = ""
    try:
        status = scope.t.query(":TRIGger:STATus?", timeout=10.0).strip()
    except AfeLabError:
        pass
    return {"depth": depth, "trigger_status": status}


def read_range(
    scope: RigolMHO,
    channel: int,
    start: int,
    stop: int,
    chunk_points: int,
    *,
    block_timeout: float = 60.0,
    label: str = "",
) -> ReadResult:
    """按 ``chunk_points`` 分块读 [start, stop],逐块计时。

    刻意不走 ``read_waveform()``:那个只给总耗时,而这里要**每块**的时间
    (固定开销 vs 带宽的区别全在块的分布里)。
    """
    result = ReadResult(label=label or f"ch{channel}", channel=channel,
                        start=start, stop=stop, chunk_points=chunk_points)
    try:
        scope.t.write(f":WAVeform:SOURce CHANnel{channel}")
        scope.t.write(":WAVeform:FORMat WORD")
        fmt = scope.t.query(":WAVeform:FORMat?", timeout=10.0).strip().upper()
        if not (fmt.startswith("WORD") or fmt == "1"):
            raise AfeLabError(f"波形格式未生效:回读 {fmt!r}")
        scope.t.write(":WAVeform:MODE RAW")

        t0 = time.perf_counter()
        preamble = scope.read_preamble()
        result.preamble_s = time.perf_counter() - t0
        result.x_increment = float(getattr(preamble, "x_increment", 0.0) or 0.0)

        position = start
        while position <= stop:
            block_stop = min(position + chunk_points - 1, stop)
            t0 = time.perf_counter()
            scope.t.write(f":WAVeform:STARt {position}")
            scope.t.write(f":WAVeform:STOP {block_stop}")
            body = scope.t.query_block(":WAVeform:DATA?", timeout=block_timeout)
            elapsed = time.perf_counter() - t0
            result.blocks.append(BlockTiming(seconds=elapsed, points=len(body) // 2))
            position = block_stop + 1
    except AfeLabError as exc:
        result.error = f"{type(exc).__name__}: {exc}"
    return result


def micro_overhead(scope: RigolMHO, channel: int = 1, blocks: int = 10,
                   block_points: int = 1_000) -> dict[str, float]:
    """读 ``blocks`` 小块(每块 1 000 点)直接量"每块固定开销"。

    拟合是从大块推出来的;这里用最小的块正着量一次,两者互相印证 ——
    数据量只有 20 KB,时间几乎全是往返与逐块处理。
    """
    result = read_range(scope, channel, 1, blocks * block_points, block_points,
                        block_timeout=60.0, label="micro")
    if result.error or not result.blocks:
        return {"error": result.error or "没有取到块"}
    times = result.block_times
    return {
        "blocks": len(times),
        "block_points": block_points,
        "median_s": round(statistics.median(times), 4),
        "min_s": round(min(times), 4),
        "max_s": round(max(times), 4),
        "total_s": round(result.total_s, 3),
    }


def fit_overhead_and_bandwidth(results: list[ReadResult]) -> dict[str, float] | None:
    """用"每块中位耗时 vs 每块字节数"拟合 ``t = a + bytes / BW``。

    块越大,固定开销被摊得越薄 —— 斜率是 1/BW,截距是每块固定开销 a。
    有了 a 和 BW,就能预测任何分块大小、任何链路的耗时尚。
    """
    points: list[tuple[float, float]] = []
    for result in results:
        if result.error or not result.blocks:
            continue
        median_s = statistics.median(result.block_times)
        median_points = statistics.median([b.points for b in result.blocks])
        points.append((median_points * 2 / 1e6, median_s))     # (MB, 秒)
    if len(points) < 2:
        return None

    n = len(points)
    mean_x = sum(p[0] for p in points) / n
    mean_y = sum(p[1] for p in points) / n
    denom = sum((x - mean_x) ** 2 for x, _ in points)
    if denom <= 0:
        return None
    slope = sum((x - mean_x) * (y - mean_y) for x, y in points) / denom
    intercept = mean_y - slope * mean_x
    if slope <= 0:
        return None
    return {
        "overhead_s_per_block": round(max(intercept, 0.0), 4),
        "bandwidth_mb_per_s": round(1.0 / slope, 3),
        "points_used": n,
    }


def predict_total_seconds(
    *, depth: int, channels: int, chunk_points: int,
    overhead_s: float, bandwidth_mb_per_s: float,
) -> float:
    """按拟合结果预测整条记录读完要多久。"""
    blocks_per_channel = -(-depth // chunk_points)      # ceil
    total_blocks = blocks_per_channel * channels
    megabytes = depth * channels * 2 / 1e6
    return total_blocks * overhead_s + megabytes / bandwidth_mb_per_s


# ------------------------------------------------------------ 文件路径(:SAVE:)
def save_probe(scope: RigolMHO) -> dict[str, object]:
    """让示波器自己把整条内存波形写成文件,计时。

    这条路径不需要 SCPI 分块 —— 若它明显快于分块读取,说明"让仪器写文件、
    PC 只读文件"值得做(需要 SMB 或 U 盘把文件取出来)。
    """
    out: dict[str, object] = {}
    # 先探 :SAVE: 子系统在不在:不支持时查询无回复,别干等超时
    try:
        probe_reply = scope.t.query(":SAVE:STATus?", timeout=10.0).strip()
    except AfeLabError as exc:
        return {"supported": False, "reason": f"{type(exc).__name__}: {exc}"}
    if not probe_reply:
        return {"supported": False,
                "reason": ":SAVE:STATus? 无回复 —— 这台固件可能不支持 :SAVE: 子系统"}
    out["supported"] = True
    try:
        scope.t.write(":SAVE:OVERlap ON")
    except AfeLabError as exc:
        out["overlap_error"] = str(exc)

    def _wait_done(timeout: float) -> tuple[bool, float]:
        t0 = time.perf_counter()
        while time.perf_counter() - t0 < timeout:
            reply = scope.t.query(":SAVE:STATus?", timeout=10.0).strip()
            if reply in ("1", "1.0"):
                return True, time.perf_counter() - t0
            if not reply:                      # 不支持 :SAVE: 的固件:不再等
                break
            time.sleep(0.2)
        return False, time.perf_counter() - t0

    for key, command, path in (
        ("memory_bin", f":SAVE:MEMory:WAVeform C:/scpikit_profile.bin", "C:/scpikit_profile.bin"),
        ("screen_csv", f":SAVE:WAVeform C:/scpikit_profile_screen.csv",
         "C:/scpikit_profile_screen.csv"),
    ):
        entry: dict[str, object] = {"command": command, "path": path}
        try:
            t0 = time.perf_counter()
            scope.t.write(command)
            entry["first_status"] = scope.t.query(":SAVE:STATus?", timeout=10.0).strip()
            done, waited = _wait_done(SAVE_TIMEOUT_S)
            entry["seconds"] = round(time.perf_counter() - t0, 3)
            entry["completed"] = done
            entry["polled_s"] = round(waited, 3)
            # 0.05 s 写完 2500 万点在物理上不可能 —— 必须查错误队列,
            # 否则"完成"两个字会把一条静默失效当成好消息
            entry["errors_after"] = scope.drain_errors()
        except AfeLabError as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"
        out[key] = entry
    return out


def smb_probe(scope: RigolMHO) -> dict[str, object]:
    """探 SMB 子系统在不在(只查询,不设置,不连接)。"""
    out: dict[str, object] = {}
    for name, command in (
        ("con_state", ":SAVe:SMB:CONState?"),
        ("server_path", ":SAVe:SMB:SERVerpath?"),
        ("autoconnect", ":SAVe:SMB:AUToconnect?"),
    ):
        try:
            reply = scope.t.query(command, timeout=10.0).strip()
            out[name] = reply if reply else "(空回复:固件可能不支持)"
        except AfeLabError as exc:
            out[name] = f"失败:{type(exc).__name__}: {exc}"
    out["error_queue"] = scope.drain_errors()
    return out


def parallel_connection_probe(host: str, port: int, first: TcpTransport) -> dict[str, object]:
    """能不能同时开第二条 TCP 连接?能的话两路通道就能并行读。"""
    try:
        with TcpTransport(host, port=port, connect_timeout=3.0) as second:
            idn = second.query("*IDN?", timeout=5.0).strip()
        still = first.query("*IDN?", timeout=5.0).strip()
        return {"accepted": True, "second_idn": idn, "first_still_alive": bool(still)}
    except AfeLabError as exc:
        return {"accepted": False, "error": f"{type(exc).__name__}: {exc}"}


def parallel_read_test(
    host: str, port: int, chunk_points: int, window_stop: int,
    channels: tuple[int, ...] = (1, 2), timeout: float = 180.0,
) -> dict[str, object]:
    """两条独立连接**同时**读两路,与串行比墙钟。

    第二步已经确认第二条 TCP 连接会被接受;能不能真的并行,还得看示波器
    的 SCPI 服务端是否同时服务两个 DATA? 请求。若服务端内部排队,墙钟不变。
    """
    import threading

    results: dict[int, ReadResult] = {}
    transports = [TcpTransport(host, port=port) for _ in channels]

    def worker(channel: int, transport: TcpTransport) -> None:
        try:
            driver = RigolMHO(transport)
            results[channel] = read_range(driver, channel, 1, window_stop, chunk_points,
                                          block_timeout=timeout, label=f"parallel-ch{channel}")
        except AfeLabError as exc:
            failed = ReadResult(label=f"parallel-ch{channel}", channel=channel,
                                start=1, stop=window_stop, chunk_points=chunk_points)
            failed.error = f"{type(exc).__name__}: {exc}"
            results[channel] = failed

    thread_wall = time.perf_counter()
    threads = [threading.Thread(target=worker, args=(ch, t))
               for ch, t in zip(channels, transports)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        for transport in transports:
            transport.close()
    wall = time.perf_counter() - thread_wall

    serial = sum(r.total_s for r in results.values())
    return {
        "chunk_points": chunk_points,
        "window_points": window_stop,
        "wall_s": round(wall, 3),
        "serial_sum_s": round(serial, 3),
        "speedup": round(serial / wall, 2) if wall > 0 else None,
        "errors": [r.error for r in results.values() if r.error],
    }


# --------------------------------------------------------------------- 报告
def render(report: dict[str, object]) -> str:
    lines: list[str] = []

    def add(text: str = "") -> None:
        lines.append(text)

    add("# 传输 profiling 报告")
    add(f"时间 {report['started_at']}   工具 scripts/transfer_probe.py")
    add(f"链路 [{report.get('link_label')}]  本机 {report.get('local_ip') or '(fake)'}"
        f" → 示波器 {report.get('scope_address')}")
    add(f"深度 {report['depth']:,} 点  时基 {report['timebase_s_per_div']} s/div  "
        f"预计采样率 {report['sample_rate_hz']:.3g} Sa/s")

    add()
    add("## 0. 环境与链路")
    for row in report["instruments"]:            # type: ignore[union-attr]
        add(f"  {row['role']:9s} {row['address']:22s} {row['model']:12s}"
            f" 序列号 {row['serial']}  固件 {row['firmware']}")
    lat = report["latency"]                       # type: ignore[assignment]
    add(f"  指令往返延迟中位数:{lat['idn_median_ms']} ms (*IDN?),"
        f"{lat['short_query_median_ms']} ms (:ACQuire:MDEPth?),n={lat['samples']}")

    add()
    add("## 1. 首触延迟(采集就绪后第一次取数)")
    ft = report["first_touch"]                    # type: ignore[assignment]
    add(f"  STOP 后读 1 000 点:{ft['seconds']:.3f} s")
    add(f"  → {'⚠ 几十秒量级:像是一次性的仪器内部暂存' if ft['seconds'] > 5 else '很快:没有一次性暂存,55 s 另有出处'}")

    pre = report.get("preamble") or {}
    if pre:
        add(f"  采样间隔核对:前导码 x_increment={pre.get('x_increment')} s/点 "
            f"→ {pre.get('preamble_sample_rate_hz')} Sa/s;"
            f"按 深度/(10×时基)= {pre.get('expected_sample_rate_hz')} Sa/s;"
            f"仪器回读 {pre.get('reported_sample_rate_hz')} Sa/s"
            + ("  ⚠ 三者不一致,要查" if pre.get("mismatch") else "  ✓ 一致"))

    add()
    add("## 1b. 小块往返开销(1 000 点/块 × 10 块)")
    micro = report.get("micro") or {}
    if micro.get("error"):
        add(f"  ❌ {micro['error']}")
    else:
        add(f"  每块中位 {micro.get('median_s')} s(最小 {micro.get('min_s')},"
            f"最大 {micro.get('max_s')})→ 单块往返 + 逐块处理的底价")

    add()
    add("## 2. 分块扫描(固定窗口,单通道)")
    add(f"  {'块大小':>10s} {'块数':>5s} {'总耗时':>9s} {'每块中位':>10s}"
        f" {'每块最大':>10s} {'有效吞吐':>10s} {'点数校验':>8s}")
    for row in report["chunk_scan"]:              # type: ignore[union-attr]
        if row.get("error"):
            add(f"  {row['chunk_points']:>10,} {'-':>5s}   ❌ {row['error']}")
            continue
        add(f"  {row['chunk_points']:>10,} {row['blocks']:>5d} {row['total_s']:>8.2f}s"
            f" {row['block_median_s']:>9.4f}s {row['block_max_s']:>9.4f}s"
            f" {row['mb_per_s']:>8.2f}MB/s {'✓' if row['points_ok'] else '✗':>8s}")

    fit = report.get("fit")
    if fit:
        add()
        add(f"  拟合 t = a + bytes/BW:每块固定开销 a = {fit['overhead_s_per_block']:.4f} s,"
            f"有效带宽 BW = {fit['bandwidth_mb_per_s']:.2f} MB/s")

    add()
    add("## 3. 全量对照(整条记录,双通道)")
    for row in report["full_reads"]:              # type: ignore[union-attr]
        if row.get("error"):
            add(f"  {row['label']}: ❌ {row['error']}")
            continue
        add(f"  {row['label']}:{row['blocks']} 块,{row['total_s']:.2f} s,"
            f"{row['megabytes']:.1f} MB,有效 {row['mb_per_s']:.2f} MB/s")

    add()
    add("## 4. 文件路径(:SAVE:,让示波器自己写文件)")
    sv = report["save"]                           # type: ignore[assignment]
    if sv.get("supported") is False:
        add(f"  :SAVE: 不可用 —— {sv.get('reason')}")
    else:
        for key, label in (("memory_bin", "内存波形 → C:/x.bin"),
                           ("screen_csv", "屏幕波形 → C:/x.csv")):
            entry = sv.get(key) or {}
            if entry.get("error"):
                add(f"  {label}:❌ {entry['error']}")
            else:
                add(f"  {label}:{entry.get('seconds')} s"
                    f"({'已完成' if entry.get('completed') else '超时未完成'})"
                    f"  首次状态 {entry.get('first_status')!r}")
                if entry.get("errors_after"):
                    add(f"      ⚠ 保存后错误队列:{entry['errors_after']}")
                seconds = entry.get("seconds") or 0.0
                if seconds < 1.0 and label.startswith("内存"):
                    add("      ⚠ 不到 1 s 就'完成' —— 2500 万点在物理上写不完,"
                        "这一条要当'未证实',不是好消息")
    smb = report["smb"]                           # type: ignore[assignment]
    add(f"  SMB 子系统:CONState?={smb.get('con_state')}  SERVerpath?={smb.get('server_path')}")

    add()
    add("## 5. 并发连接与并行读")
    accepted = report["parallel"].get("accepted")
    verdict = {True: "接受", False: "拒绝", None: "未测"}[accepted]
    add(f"  第二条 TCP 连接:{verdict}  {report['parallel']}")
    pr = report.get("parallel_read") or {}
    if pr:
        add(f"  两路并行读(块 {pr.get('chunk_points'):,},{pr.get('window_points'):,} 点):"
            f"墙钟 {pr.get('wall_s')} s,串行合计 {pr.get('serial_sum_s')} s,"
            f"加速 {pr.get('speedup')}×")
        if pr.get("errors"):
            add(f"      ⚠ 并行读出错:{pr['errors']}")

    add()
    add("## 6. 结论与预测")
    for line in report["conclusions"]:            # type: ignore[union-attr]
        add(f"  {line}")
    return "\n".join(lines) + "\n"


def build_conclusions(report: dict[str, object]) -> list[str]:
    """把实测数字拆成"指令开销 / 数据传输",再判断瓶颈在哪。

    第一版这里只看线性拟合的截距 a,结果在 WiFi 上把"每 MB 成本"错算成了
    "每块开销" —— 因为块越小、每 MB 越贵(100k 块 1.4 s/MB,2M 块 0.6 s/MB),
    拟合出来的截距根本不是指令往返。所以这里改成用两个**直接测到**的量:

    * ``micro``:1k 点/块 的中位耗时 ≈ 单块指令开销(几乎不含数据);
    * 最大成功块的吞吐 ≈ 这条链路上能拿到的最好数据速率。
    """
    out: list[str] = []
    if report.get("fake"):
        out.append("⚠ fake 模式:下面的数字只验证流程,不能当结论")

    depth = int(report["depth"])          # type: ignore[arg-type]
    channels = int(report["channels"])    # type: ignore[arg-type]
    megabytes = depth * channels * 2 / 1e6
    blocks_now = (-(-depth // 100_000)) * channels

    baseline = next(
        (r for r in report["full_reads"]                     # type: ignore[union-attr]
         if str(r.get("label", "")).startswith("现状")), None)
    if baseline and baseline.get("total_s"):
        out.append(f"现状整条记录({depth:,} 点 × {channels} 路,100k 分块,{blocks_now} 块)"
                   f"实测 {baseline['total_s']:.1f} s = {baseline['mb_per_s']:.2f} MB/s")

    micro = (report.get("micro") or {}).get("median_s")      # type: ignore[union-attr]
    if micro:
        out.append(f"单块指令开销(1k 点/块,实测)≈ {micro * 1000:.0f} ms → "
                   f"现状 {blocks_now} 块的指令开销约 {blocks_now * micro:.1f} s")

    scan = [r for r in report["chunk_scan"]               # type: ignore[union-attr]
            if not r.get("error") and r.get("block_median_s")]
    if scan:
        best = max(scan, key=lambda r: r["chunk_points"])
        best_mb_per_s = best["chunk_points"] * 2 / 1e6 / best["block_median_s"]
        out.append(f"最大成功块 {best['chunk_points']:,} 点 → 每块 {best['block_median_s']:.2f} s"
                   f" = {best_mb_per_s:.2f} MB/s(这条链路能拿到的最好速率)")
        slow = min(scan, key=lambda r: r["chunk_points"])
        slow_mb_per_s = slow["chunk_points"] * 2 / 1e6 / slow["block_median_s"]
        out.append(f"最小块 {slow['chunk_points']:,} 点 → {slow_mb_per_s:.2f} MB/s "
                   f"(块小的时候每 MB 明显更贵:{best_mb_per_s / slow_mb_per_s:.1f}× 差距)")

        # 分解:指令开销(实测小块)+ 数据时间(按最好速率)
        if micro:
            data_s = megabytes / best_mb_per_s
            cmd_s = blocks_now * micro
            out.append(f"分解(现状 100k 分块):指令开销约 {cmd_s:.1f} s,"
                       f"数据时间约 {data_s:.1f} s → "
                       + ("指令/往返主导" if cmd_s > data_s else "带宽主导"))
        for chunk in (100_000, 1_000_000, 2_000_000, 5_000_000):
            blocks = (-(-depth // chunk)) * channels
            predicted = blocks * (micro or 0.0) + megabytes / best_mb_per_s
            out.append(f"  分块 {chunk:>9,} 点({blocks:>3d} 块)→ 按实测速率预测 "
                       f"{predicted:6.1f} s")
        out.append("换链路的前提是示波器那头喂得比这更快;LAN 是百兆口,上限 12.5 MB/s,"
                   "USB-TMC 名义 480 Mbps 但本机实测不通")
    latency = report["latency"]                            # type: ignore[assignment]
    out.append(f"指令往返延迟 {latency['idn_median_ms']} ms —— "
               f"任何分块的固定开销都不可能低于它")
    return out


# ----------------------------------------------------------------------- 主流程
def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="25 Mpts 传输 profiling:分块、往返、带宽、文件路径",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--scope", default="auto", help='"auto" 扫网段,或 IP[:端口]')
    p.add_argument("--subnet", default="192.168.1.", help='"auto" 时扫的网段')
    p.add_argument("--depth", type=int, default=25_000_000, help="存储深度")
    p.add_argument("--freq", type=float, default=1_000.0, help="用来推时基的频率 Hz")
    p.add_argument("--channels", type=int, default=2, choices=(1, 2), help="读几路")
    p.add_argument("--chunks", default="100000,250000,500000,1000000,2000000,5000000",
                   help="分块扫描的块大小(逗号分隔)")
    p.add_argument("--window", type=int, default=2_000_000,
                   help="分块扫描读多大窗口(点数,单通道)")
    p.add_argument("--quick", action="store_true", help="跳过全量 25M 对照")
    p.add_argument("--no-save", action="store_true", help="跳过 :SAVE: 文件路径测试")
    p.add_argument("--no-smb", action="store_true", help="跳过 SMB 探测")
    p.add_argument("--no-parallel", action="store_true", help="跳过两路并行读测试")
    p.add_argument("--with-stimulus", action="store_true",
                   help="让发生器输出 0.2 Vpp 正弦(默认不动发生器)")
    p.add_argument("--out", default="data/profile", help="报告目录")
    p.add_argument("--label", default="",
                   help="给这次测量起个名字(默认用本机出口地址),比如 wifi / wired")
    p.add_argument("--fake", action="store_true",
                   help="用假示波器彩排(深度压到 20 万点,只验证流程)")
    args = p.parse_args(argv)

    depth = snap_memory_depth(int(args.depth))
    if args.fake and depth > 200_000:
        depth = 200_000
        print(f"(--fake:深度压到 {depth:,} 点,只验证流程)")
    timebase = timebase_for(args.freq, depth)
    started_at = time.strftime("%Y%m%dT%H%M%S")
    print(f"传输 profiling:深度 {depth:,} 点,时基 {timebase:g} s/div,"
          f"读 {args.channels} 路;不动发生器与电源的输出"
          + ("(--with-stimulus 除外)" if args.with_stimulus else ""))

    if args.fake:
        scope_host, scope_port = "fake", 0
        found = None
    else:
        try:
            addresses, found = resolve_bench({"scope": args.scope}, subnet=args.subnet)
        except AfeLabError as exc:
            print(f"没找到示波器:{exc}", file=sys.stderr)
            return 2
        scope_host, scope_port = addresses["scope"]

    instrument_rows: list[dict[str, str]] = []
    if found is not None:
        for endpoint in found.endpoints:
            instrument_rows.append({
                "role": endpoint.role, "address": endpoint.address,
                "model": endpoint.model, "serial": endpoint.serial,
                "firmware": endpoint.firmware,
            })

    if args.fake:
        from scpikit.instruments.scope.fake import FakeRigolTransport
        scope = RigolMHO(FakeRigolTransport(memory_depth=depth, channel_scale=0.2,
                                           timebase_scale=timebase,
                                           signal_freq=args.freq, amplitude_v=0.1))
        transport = scope.t
    else:
        transport = TcpTransport(scope_host, port=scope_port)
        scope = RigolMHO(transport)
    stimulus = None
    report: dict[str, object] = {}
    try:
        ident = scope.identify()
        instrument_rows = [r for r in instrument_rows if r["role"] == "scope"] or [{
            "role": "scope", "address": f"{scope_host}:{scope_port}",
            "model": ident.model, "serial": ident.serial, "firmware": ident.firmware,
        }]
        local_ip = "" if args.fake else local_address_for(scope_host, scope_port)
        link_label = args.label or local_ip or ("fake" if args.fake else "unknown")
        print(f"示波器 {ident.model} 序列号 {ident.serial} 固件 {ident.firmware} "
              f"@ {scope_host}:{scope_port}")
        print(f"本机出口地址 {local_ip or '(fake)'} → 链路标签 [{link_label}]")
        stale = scope.drain_errors()
        if stale:
            print(f"清掉 {len(stale)} 条历史错误")

        header("0. 链路延迟基线")
        latency = link_latency(scope)
        print(f"  *IDN? 中位 {latency['idn_median_ms']} ms;"
              f"短查询中位 {latency['short_query_median_ms']} ms")

        original = scope.snapshot(channels=(1, 2))

        header(f"配置:{depth:,} 点,{timebase:g} s/div")
        applied = scope.configure_for_measurement(
            channels=(1, 2), vertical_scale=0.2, timebase_scale=timebase,
            memory_depth=depth,
        )
        print(f"  回读:深度 {applied.get('memory_depth')},"
              f"时基 {applied.get('timebase_s_per_div')} s/div,"
              f"采样率 {applied.get('sample_rate_hz')} Sa/s")
        report["sample_rate_hz"] = applied.get("sample_rate_hz")
        report["timebase_s_per_div"] = applied.get("timebase_s_per_div")

        if args.with_stimulus:
            gen_host, gen_port = (scope_host, scope_port)
            try:
                gen_addr, _ = resolve_bench({"generator": "auto"}, subnet=args.subnet)
                gen_host, gen_port = gen_addr["generator"]
            except AfeLabError as exc:
                print(f"  ! 没找到发生器:{exc}")
            else:
                gen_transport = TcpTransport(gen_host, port=gen_port)
                stimulus = Sdg3162X(gen_transport)
                stimulus.safe_off()
                for channel in (1, 2):
                    stimulus.set_load(channel, None)
                    stimulus.set_waveform(channel, freq_hz=args.freq,
                                          amplitude_vpp=0.2, offset_v=0.0)
                    stimulus.set_output(channel, True)
                print(f"  发生器 {gen_host} 已输出 0.2 Vpp {args.freq:g} Hz(CH1/CH2)")

        header("采集一条记录")
        acquired = acquire_once(scope, settle_s=1.5)
        print(f"  内存记录:{acquired['depth']:,} 点,触发状态 {acquired['trigger_status']}")
        report["depth"] = acquired["depth"]
        report["channels"] = args.channels

        header("1. 首触延迟")
        first = read_range(scope, 1, 1, 1_000, 1_000,
                           block_timeout=FIRST_TOUCH_TIMEOUT_S, label="first_touch")
        if first.error:
            print(f"  ❌ {first.error}")
            report["first_touch"] = {"seconds": -1.0, "error": first.error}
        else:
            print(f"  读 1 000 点:{first.total_s:.3f} s"
                  f"(preamble 读前导码 {first.preamble_s:.3f} s)")
            report["first_touch"] = {
                "seconds": round(first.total_s, 3),
                "preamble_s": round(first.preamble_s, 3),
            }

        header("1b. 小块往返开销(每块 1 000 点 × 10 块)")
        micro = micro_overhead(scope)
        report["micro"] = micro
        if micro.get("error"):
            print(f"  ❌ {micro['error']}")
        else:
            print(f"  每块中位 {micro['median_s']:.4f} s(最小 {micro['min_s']},"
                  f"最大 {micro['max_s']})→ 这就是单块往返 + 逐块处理的底价")

        header("2. 分块扫描")
        window_stop = min(int(args.window), int(acquired["depth"]))
        chunk_list = [int(x) for x in args.chunks.split(",") if x.strip()]
        chunk_scan: list[dict[str, object]] = []
        results: list[ReadResult] = []
        for chunk in chunk_list:
            result = read_range(scope, 1, 1, window_stop, chunk,
                                block_timeout=120.0, label=f"chunk{chunk}")
            results.append(result)
            entry = result.as_dict()
            entry["blocks"] = len(result.blocks)
            chunk_scan.append(entry)
            if result.error:
                print(f"  块 {chunk:>9,}:❌ {result.error}")
            else:
                print(f"  块 {chunk:>9,}:{entry['blocks']:>3d} 块 "
                      f"{entry['total_s']:.2f} s,每块中位 {entry['block_median_s']:.4f} s,"
                      f"有效 {entry['mb_per_s']:.2f} MB/s"
                      f"{'' if entry['points_ok'] else '  ⚠ 点数不符'}")
        report["chunk_scan"] = chunk_scan
        report["fit"] = fit_overhead_and_bandwidth(results)

        x_increment = next((r.x_increment for r in results if r.x_increment), 0.0)
        if x_increment:
            fs_preamble = 1.0 / x_increment
            fs_expected = int(acquired["depth"]) / (10.0 * timebase)
            fs_reported = float(applied.get("sample_rate_hz") or 0.0)
            mismatch = (
                abs(fs_preamble - fs_expected) / fs_expected > 0.05
                or (fs_reported and abs(fs_reported - fs_preamble) / fs_preamble > 0.05)
            )
            report["preamble"] = {
                "x_increment": round(x_increment, 12),
                "preamble_sample_rate_hz": round(fs_preamble, 3),
                "expected_sample_rate_hz": round(fs_expected, 3),
                "reported_sample_rate_hz": fs_reported,
                "mismatch": mismatch,
            }
            print(f"  采样间隔核对:前导码 {fs_preamble:.3g} Sa/s,公式 {fs_expected:.3g} Sa/s,"
                  f"回读 {fs_reported:.3g} Sa/s"
                  + ("  ⚠ 不一致" if mismatch else "  ✓"))
        if report["fit"]:
            fit = report["fit"]
            print(f"  拟合:a = {fit['overhead_s_per_block']:.4f} s/块,"      # type: ignore[index]
                  f"BW = {fit['bandwidth_mb_per_s']:.2f} MB/s")

        header("3. 全量对照")
        full_reads: list[dict[str, object]] = []
        if args.quick:
            print("  (--quick:跳过)")
        else:
            candidates: list[tuple[str, int]] = [("现状 100k 分块", 100_000)]
            if report["fit"]:
                # 挑一个"接近但不超过窗口扫描里成功的最大块"的块
                ok = [r for r in results if not r.error]
                if ok:
                    best_chunk = max(r.chunk_points for r in ok)
                    if best_chunk != 100_000:
                        candidates.append((f"分块 {best_chunk:,}", best_chunk))
            for label, chunk in candidates:
                total = ReadResult(label=label, channel=0, start=1, stop=1,
                                   chunk_points=chunk)
                for channel in (1, 2)[: args.channels]:
                    part = read_range(scope, channel, 1, int(acquired["depth"]), chunk,
                                      block_timeout=300.0, label=label)
                    total.blocks.extend(part.blocks)
                    if part.error:
                        total.error = part.error
                        break
                entry = total.as_dict()
                entry["blocks"] = len(total.blocks)
                entry["label"] = label
                full_reads.append(entry)
                if total.error:
                    print(f"  {label}:❌ {total.error}")
                else:
                    print(f"  {label}:{entry['blocks']} 块,{entry['total_s']:.2f} s,"
                          f"{entry['megabytes']:.1f} MB,有效 {entry['mb_per_s']:.2f} MB/s")
        report["full_reads"] = full_reads

        header("4. 文件路径(:SAVE:)")
        if args.no_save:
            print("  (--no-save:跳过)")
            report["save"] = {}
        else:
            report["save"] = save_probe(scope)
            if report["save"].get("supported") is False:
                print(f"  :SAVE: 不可用 —— {report['save'].get('reason')}")
            for key in (() if report["save"].get("supported") is False
                        else ("memory_bin", "screen_csv")):
                entry = report["save"].get(key, {})         # type: ignore[union-attr]
                if entry.get("error"):
                    print(f"  {key}:❌ {entry['error']}")
                else:
                    print(f"  {key}:{entry.get('seconds')} s"
                          f"({'已完成' if entry.get('completed') else '超时未完成'})")
        if args.no_smb:
            report["smb"] = {}
        else:
            report["smb"] = smb_probe(scope)
            print(f"  SMB:CONState?={report['smb'].get('con_state')}")  # type: ignore[union-attr]

        header("5. 并发连接与并行读")
        if args.fake:
            report["parallel"] = {"accepted": None, "note": "fake 模式不测"}
            report["parallel_read"] = {}
        else:
            report["parallel"] = parallel_connection_probe(scope_host, scope_port, transport)
            print(f"  第二条连接:{report['parallel']}")
            if report["parallel"].get("accepted") and not args.no_parallel:
                okchunks = [r for r in results if not r.error]
                chunk = max((r.chunk_points for r in okchunks), default=1_000_000)
                report["parallel_read"] = parallel_read_test(
                    scope_host, scope_port, chunk, window_stop)
                pr = report["parallel_read"]
                print(f"  两路并行读(块 {pr['chunk_points']:,},{pr['window_points']:,} 点):"
                      f"墙钟 {pr['wall_s']} s vs 串行合计 {pr['serial_sum_s']} s"
                      f" → 加速 {pr['speedup']}×")
            else:
                report["parallel_read"] = {}

        report["latency"] = latency
        report["fake"] = bool(args.fake)
        report["local_ip"] = local_ip
        report["link_label"] = link_label
        report["scope_address"] = f"{scope_host}:{scope_port}"
        report["instruments"] = instrument_rows
        report["started_at"] = started_at
        report["conclusions"] = build_conclusions(report)
    except AfeLabError as exc:
        print(f"\n失败:{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        try:
            if stimulus is not None:
                stimulus.safe_off()
            scope.t.write(":STOP")
            # 尽力恢复进去时的设置:只改回去定过的三项
            scope.set_channel(1, scale=float(original["channels"]["1"]["scale_v_per_div"]),
                              verify=False)
            scope.set_channel(2, scale=float(original["channels"]["2"]["scale_v_per_div"]),
                              verify=False)
            scope.set_timebase(float(original["timebase_s_per_div"]), verify=False)
            scope.set_acquire(memory_depth=int(original["memory_depth"]), verify=False)
            left = scope.drain_errors()
            if left:
                print(f"收尾:错误队列还有 {len(left)} 条,最近 {left[-1]}")
        except (AfeLabError, KeyError, TypeError, ValueError) as exc:
            print(f"收尾提示:{type(exc).__name__}: {exc}")
        transport.close()

    text = render(report)
    out_dir = pathlib.Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    txt_path = out_dir / f"transfer_profile_{started_at}.txt"
    json_path = out_dir / f"transfer_profile_{started_at}.json"
    txt_path.write_text(text, encoding="utf-8")
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str),
                         encoding="utf-8")
    print(text)
    print(f"报告已写:{txt_path}\n         {json_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
