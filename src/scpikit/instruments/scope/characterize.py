"""示波器表征:一次跑完"摸透这台机器"需要的所有可自动化项目。

设计原则:

1. **默认不改任何设置。** 状态清单、SCPI 延迟、传输速率、存储深度扫描、AFG 探测
   都不需要动仪器;扫描深度这类必须改设置的项目,结束后按原样恢复并打印确认。
2. **没有对应接线就不产出数字。** 通道匹配、噪声本底、触发统计需要特定的物理接线,
   用命令行开关显式开启。宁可不测,也不给一个看起来像结果、其实是错的数字。
3. **报告可以直接贴。** 输出是 Markdown,同时写进 data/characterize/<时间戳>/。
"""

from __future__ import annotations

import argparse
import json
import platform
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from ...errors import AfeLabError, InvalidMeasurement, SettingMismatch
from ...transport import TcpTransport
from ..scope.mho954 import RigolMHO

# 存储深度候选值(点数)。型号支持的档位由"设进去再回读"确定,不靠猜。
DEPTH_CANDIDATES = [
    1_000, 10_000, 100_000, 1_000_000, 10_000_000,
    25_000_000, 50_000_000, 100_000_000,
]

# 噪声本底测量用的垂直档位
NOISE_SCALES = [0.05, 0.1, 0.2, 0.5, 1.0]


def _display_text(value: object) -> str:
    return "ON" if str(value).strip().upper() in ("ON", "1", "TRUE", "YES") else "OFF"


# --------------------------------------------------------------------- 状态存取
def read_state(driver: RigolMHO) -> dict:
    """把仪器当前设置完整读下来,供结束后恢复。"""
    t = driver.t
    state: dict = {"channels": {}, "timebase": {}, "acquire": {}, "waveform": {}}
    for ch in (1, 2, 3, 4):
        state["channels"][ch] = driver.get_channel(ch)
    state["timebase"] = {
        "scale": float(t.query(":TIMebase:MAIN:SCALe?", timeout=driver.timeout)),
        "offset": float(t.query(":TIMebase:MAIN:OFFSet?", timeout=driver.timeout)),
    }
    state["acquire"] = {
        "mdepth": int(float(t.query(":ACQuire:MDEPth?", timeout=driver.timeout))),
        "type": t.query(":ACQuire:TYPE?", timeout=driver.timeout),
    }
    state["waveform"] = {
        "source": t.query(":WAVeform:SOURce?", timeout=driver.timeout),
        "format": t.query(":WAVeform:FORMat?", timeout=driver.timeout),
        "mode": t.query(":WAVeform:MODE?", timeout=driver.timeout),
    }
    return state


def restore_state(driver: RigolMHO, state: dict) -> list[str]:
    """按读下来的状态恢复。返回恢复失败项(空表示全部还原)。"""
    problems: list[str] = []
    t = driver.t
    for ch, cfg in state["channels"].items():
        try:
            driver.set_channel(
                int(ch),
                display=str(cfg["display"]).upper().startswith("ON"),
                coupling=str(cfg["coupling"]),
                probe=float(cfg["probe"]),
                bwlimit=str(cfg["bwlimit"]),
                verify=False,
            )
            driver.set_channel(
                int(ch),
                scale=float(cfg["scale_v_per_div"]),
                offset=float(cfg["offset_v"]),
                verify=False,
            )
        except AfeLabError as exc:
            problems.append(f"CH{ch}: {exc}")
    try:
        driver.set_acquire(
            memory_depth=state["acquire"]["mdepth"],
            acquire_type=str(state["acquire"]["type"]),
            verify=False,
        )
        driver.set_timebase(
            state["timebase"]["scale"], offset=state["timebase"]["offset"], verify=False
        )
        t.write(":WAVeform:FORMat WORD")
        t.write(f":WAVeform:MODE {state['waveform']['mode']}")
    except AfeLabError as exc:
        problems.append(f"时基/采集: {exc}")
    return problems


# --------------------------------------------------------------------- 各阶段
def stage_inventory(driver: RigolMHO, state: dict) -> tuple[list[str], dict]:
    """只读状态清单。"""
    lines = ["| 通道 | 显示 | 档位 V/div | 偏移 V | 耦合 | 探头 | 带宽限制 |",
             "|---|---|---|---|---|---|---|"]
    for ch, cfg in state["channels"].items():
        lines.append(
            f"| CH{ch} | {_display_text(cfg['display'])} | {float(cfg['scale_v_per_div']):g} | "
            f"{float(cfg['offset_v']):g} | {cfg['coupling']} | "
            f"{float(cfg['probe']):g}x | {cfg['bwlimit']} |"
        )
    srate = float(driver.t.query(":ACQuire:SRATe?", timeout=driver.timeout))
    data = {
        "timebase_s_per_div": state["timebase"]["scale"],
        "timebase_offset_s": state["timebase"]["offset"],
        "memory_depth": state["acquire"]["mdepth"],
        "acquire_type": state["acquire"]["type"],
        "sample_rate_hz": srate,
        "window_s": state["timebase"]["scale"] * 10.0,
    }
    extra = [
        "",
        "| 项 | 值 |",
        "|---|---|",
        f"| 时基 | {data['timebase_s_per_div']:g} s/div(窗口 {data['window_s']:g} s) |",
        f"| 存储深度 | {data['memory_depth']} 点 |",
        f"| 采集类型 | {data['acquire_type']} |",
        f"| 采样率 | {srate / 1e6:.4f} MSa/s |",
        f"| 触发状态 | {driver.t.query(':TRIGger:STATus?', timeout=driver.timeout)} |",
    ]
    return lines + extra, data


def stage_scpi_latency(driver: RigolMHO, n: int = 100) -> tuple[list[str], dict]:
    """一次最小往返(*IDN?)的延迟分布 —— 每次试验的固定开销。"""
    samples: list[float] = []
    for _ in range(n):
        t0 = time.perf_counter()
        driver.t.query("*IDN?", timeout=driver.timeout)
        samples.append((time.perf_counter() - t0) * 1e3)  # ms
    samples.sort()
    data = {
        "samples": n,
        "min_ms": samples[0],
        "median_ms": statistics.median(samples),
        "p90_ms": samples[int(len(samples) * 0.9) - 1],
        "max_ms": samples[-1],
    }
    lines = [
        "| 项 | 值 |", "|---|---|",
        f"| 样本数 | {n} |",
        f"| 最小 / 中位 | {data['min_ms']:.2f} / {data['median_ms']:.2f} ms |",
        f"| P90 / 最大 | {data['p90_ms']:.2f} / {data['max_ms']:.2f} ms |",
    ]
    return lines, data


def force_acquisition(driver: RigolMHO, dwell: float = 0.25) -> None:
    """重新采集一次,让内存里的波形长度匹配当前的存储深度设定。

    **这一步不能省。** 在 STOP 状态下 ``:WAVeform:DATA?`` 返回的是上一次采集
    留在内存里的内容,长度由那次采集时的深度决定。只改 ``:ACQuire:MDEPth``
    就去读,拿到的是旧缓冲 —— 数字看着正常,长度却是错的。
    """
    driver.t.write(":RUN")
    time.sleep(dwell)
    driver.t.write(":STOP")


def stage_transfer(driver: RigolMHO, channel: int = 1) -> tuple[list[str], dict]:
    """波形传输耗时:屏上数据与 100k 点存储深度各测一次。

    深度固定到 100k:如果仪器当前停在 100 Mpts,按当前深度读一次要几分钟,
    测出来的也不是我们实际会用的工作点。测完立刻恢复原深度。
    """
    t = driver.t
    t.write(":STOP")  # 内存波形必须在停止状态读取
    original_depth = int(float(t.query(":ACQuire:MDEPth?", timeout=driver.timeout)))
    t.write(":ACQuire:MDEPth 100000")
    time.sleep(0.05)
    force_acquisition(driver)  # 不重新采集,读到的是上一个深度的旧缓冲
    results = {}
    lines = ["| 模式 | 点数 | 有效数据 | 耗时 | 吞吐 |", "|---|---|---|---|---|"]

    for label, raw in (("NORMal(屏上)", False), ("RAW(存储深度)", True)):
        try:
            t0 = time.perf_counter()
            wave = driver.read_waveform(channel, raw=raw, chunk_points=100_000)
            dt = time.perf_counter() - t0
        except (AfeLabError, InvalidMeasurement) as exc:
            lines.append(f"| {label} | — | — | 失败:{exc} | — |")
            continue
        payload = wave.points * 2  # WORD = 2 字节/点
        results[label] = {
            "points": wave.points, "seconds": dt,
            "bytes": payload, "bytes_per_s": payload / dt if dt else 0.0,
        }
        lines.append(
            f"| {label} | {wave.points} | {payload / 1024:.0f} KiB | {dt * 1e3:.1f} ms | "
            f"{payload / dt / 1e6 if dt else 0:.2f} MB/s |"
        )

    t.write(f":ACQuire:MDEPth {original_depth}")
    time.sleep(0.05)
    results["_depth_restored"] = original_depth
    return lines, results


def stage_transfer_scan(driver: RigolMHO) -> tuple[list[str], dict]:
    """不同记录长度与分块大小下的吞吐,用于确定最快的取波形方式。

    .. warning::
       **目前结果不可信。** 实测发现改完 ``:ACQuire:MDEPth`` 后,即使
       :func:`force_acquisition` 等待 0.25 s,读回的点数仍可能是上一次采集的
       长度。在把这个等待时间按型号标定好之前,只用它做量级参考,不要引用精确值。


    判据很简单:如果吞吐随记录长度基本不变,说明是**带宽受限**;
    如果短记录明显更慢,说明是**每次请求的固定开销主导**,那就该合并请求而不是缩短记录。
    """
    t = driver.t
    original_depth = int(float(t.query(":ACQuire:MDEPth?", timeout=driver.timeout)))
    t.write(":STOP")

    cases = [
        (10_000, 10_000),
        (100_000, 100_000),
        (100_000, 20_000),
        (1_000_000, 100_000),
        (1_000_000, 20_000),
    ]
    rows: list[tuple[int, int, int, float, float]] = []
    lines = ["| 记录长度 | 分块点数 | 实测点数 | 耗时 | 吞吐 |",
             "|---|---|---|---|---|"]
    try:
        for depth, chunk in cases:
            t.write(f":ACQuire:MDEPth {depth}")
            time.sleep(0.05)
            force_acquisition(driver)  # 必须:否则读到上一次采样的旧长度
            try:
                t0 = time.perf_counter()
                wave = driver.read_waveform(1, raw=True, chunk_points=chunk)
                dt = time.perf_counter() - t0
            except Exception as exc:  # noqa: BLE001
                lines.append(f"| {depth:,} | {chunk:,} | — | 失败:{exc} | — |")
                continue
            payload = wave.points * 2
            mbs = payload / dt / 1e6 if dt else 0.0
            rows.append((depth, chunk, wave.points, dt, mbs))
            flag = "" if wave.points == depth else f" ⚠️ 期望 {depth:,}"
            lines.append(
                f"| {depth:,} | {chunk:,} | {wave.points:,}{flag} | {dt * 1e3:.0f} ms | "
                f"{mbs:.2f} MB/s |"
            )
    finally:
        t.write(f":ACQuire:MDEPth {original_depth}")
        time.sleep(0.05)

    if rows:
        best = max(rows, key=lambda r: r[4])
        lines.append("")
        lines.append(
            f"最快组合:**记录 {best[0]:,} 点 / 分块 {best[1]:,} 点** → {best[4]:.2f} MB/s"
        )
        short = [r for r in rows if r[0] == 100_000]
        if len(short) >= 2:
            lines.append(
                "> 同一记录长度下改变分块大小,吞吐若基本不变 → 带宽受限,缩短记录才有效;"
                "若小分块明显更慢 → 固定开销主导,应合并请求。"
            )
    return lines, {"cases": [list(r) for r in rows]}


def stage_depth_scan(driver: RigolMHO) -> tuple[list[str], dict]:
    """存储深度的真实可选档位:设进去、回读、记录实际生效值。"""
    t = driver.t
    original = int(float(t.query(":ACQuire:MDEPth?", timeout=driver.timeout)))
    accepted: dict[str, int] = {}
    lines = ["| 请求 | 回读实际值 | 结果 |", "|---|---|---|"]
    for want in DEPTH_CANDIDATES:
        try:
            t.write(f":ACQuire:MDEPth {want}")
            time.sleep(0.05)
            got = int(float(t.query(":ACQuire:MDEPth?", timeout=driver.timeout)))
        except AfeLabError as exc:
            lines.append(f"| {want:,} | — | 失败:{exc} |")
            continue
        accepted[str(want)] = got
        lines.append(f"| {want:,} | {got:,} | {'✅ 精确匹配' if got == want else '⚠️ 被改成近似值'} |")
    t.write(f":ACQuire:MDEPth {original}")
    time.sleep(0.05)
    back = int(float(t.query(":ACQuire:MDEPth?", timeout=driver.timeout)))
    lines.append("")
    lines.append(f"恢复原深度 {original:,} → 回读 {back:,} {'✅' if back == original else '⚠️ 未恢复'}")
    return lines, {"accepted": accepted, "original": original, "restored": back}


def stage_afg(driver: RigolMHO) -> tuple[list[str], dict]:
    """探测内置 AFG 是否启用(后面板 2 路 BNC,选件)。

    未装 AFG 时仪器对 ``:SOURce1:FREQuency?`` 不会回任何东西 —— 查询必然超时,
    所以超时本身不是错误,判定要看**错误队列**:队列里出现 Undefined header 即未装。
    超时后必须 drain(),否则残留状态会污染后续查询。
    """
    t = driver.t
    present = False
    detail = ""
    try:
        t.query(":SYSTem:ERRor?", timeout=driver.timeout)  # 先清队列
    except AfeLabError:
        pass

    try:
        reply = t.query(":SOURce1:FREQuency?", timeout=1.5)
        t.drain()
        err = t.query(":SYSTem:ERRor?", timeout=driver.timeout)
        code = err.split(",")[0].strip().strip('"')
        present = code == "0"
        detail = f"频率回读 `{reply}`;错误队列 `{err}`"
    except AfeLabError as exc:
        t.drain()
        try:
            err = t.query(":SYSTem:ERRor?", timeout=driver.timeout)
            code = err.split(",")[0].strip().strip('"')
            present = code == "0"
            detail = f"查询无回应({exc});错误队列 `{err}` → {'支持' if present else '不支持此指令'}"
        except AfeLabError:
            detail = f"查询无回应({exc});错误队列也读不到"

    verdict = "**已启用**" if present else "**未启用或不支持**(后面板 2 路 BNC 为选件)"
    return [f"- 内置 AFG:{verdict}", f"- 依据:{detail}"], {"present": present, "detail": detail}


def stage_channel_match(
    driver: RigolMHO, freq: float, scale: float = 0.5, timebase: float = 1e-3
) -> tuple[list[str], dict]:
    """CH1 与 CH2 的一致性 —— 需要 BNC 三通把同一路信号同时送进两个通道。"""
    from ...features import project_tone

    driver.configure_for_measurement(
        channels=(1, 2), vertical_scale=scale, timebase_scale=timebase, memory_depth=100_000
    )
    driver.single_capture(timeout=10.0)
    ch1 = driver.read_waveform(1, raw=True)
    ch2 = driver.read_waveform(2, raw=True)

    fs = ch1.sample_rate
    a1, p1 = project_tone(ch1.volts, fs, freq)
    a2, p2 = project_tone(ch2.volts, fs, freq)
    ratio = a2 / a1 if a1 else float("nan")
    phase = ((p2 - p1 + 180.0) % 360.0) - 180.0

    data = {"ch1_amp_v": a1, "ch2_amp_v": a2, "ratio": ratio, "phase_diff_deg": phase}
    lines = [
        "| 项 | 值 | 判定 |", "|---|---|---|",
        f"| 激励频率 | {freq:g} Hz | — |",
        f"| CH1 幅值 | {a1 * 1e3:.3f} mVpk | — |",
        f"| CH2 幅值 | {a2 * 1e3:.3f} mVpk | — |",
        f"| **CH2 / CH1** | **{ratio:.5f}** | 与 1.00000 的差即通道间增益失配 |",
        f"| 相位差 | {phase:+.2f}° | 通道间时延,按 {freq:g} Hz 折算 |",
        "",
        f"> 增益失配 {abs(ratio - 1) * 100:.3f}% 会**直接进入每一次增益测量的系统误差**。",
    ]
    if a1 < 2e-3:
        lines.append("> ⚠️ 激励幅值过小,结论不可信。检查三通接线与信号源输出。")
    return lines, data


def stage_noise(driver: RigolMHO, timebase: float = 1e-3) -> tuple[list[str], dict]:
    """各垂直档位下的噪声本底 —— 需要输入端短接或接 50 Ω 端接。"""
    from ...features import ac_rms, dc_level

    results: dict[str, dict] = {}
    lines = ["| 垂直档位 | AC RMS(噪声) | 直流均值 | 满量程 | 噪声/满量程 |",
             "|---|---|---|---|---|"]
    driver.t.write(":ACQuire:MDEPth 100000")
    driver.set_timebase(timebase)
    for scale in NOISE_SCALES:
        try:
            driver.set_channel(1, scale=scale, offset=0.0, coupling="DC")
            driver.single_capture(timeout=5.0)
            wave = driver.read_waveform(1, raw=True)
        except (AfeLabError, InvalidMeasurement) as exc:
            lines.append(f"| {scale:g} V/div | 失败:{exc} | — | — | — |")
            continue
        rms = ac_rms(wave.volts)
        full = wave.v_ceiling - wave.v_floor
        results[f"{scale:g}"] = {"rms_v": rms, "dc_v": dc_level(wave.volts), "full_scale_v": full}
        lines.append(
            f"| {scale:g} V/div | {rms * 1e6:.1f} µVrms | {dc_level(wave.volts) * 1e3:+.3f} mV | "
            f"{full:.3f} V | {rms / full * 100:.4f}% |"
        )
    lines.append("")
    lines.append("> 被测电路噪声若低于表中的 AC RMS,**测得的是示波器自己的噪声**,不是电路的。")
    return lines, results


def stage_trigger(
    driver: RigolMHO, n: int, timeout: float = 5.0, timebase: float = 1e-3
) -> tuple[list[str], dict]:
    """连续单次采集,统计从 :SINGle 到触发完成的耗时分布。"""
    driver.t.write(":ACQuire:MDEPth 100000")
    driver.set_timebase(timebase)
    waits: list[float] = []
    failures = 0
    for _ in range(n):
        t0 = time.perf_counter()
        try:
            driver.single_capture(timeout=timeout, poll_interval=0.01)
            waits.append((time.perf_counter() - t0) * 1e3)
        except InvalidMeasurement:
            failures += 1
    if not waits:
        return ["所有尝试都未触发 —— 输入端没有可触发的信号,本项无有效数据。"], {
            "success": 0, "failures": failures
        }
    waits.sort()
    data = {
        "samples": len(waits), "failures": failures,
        "min_ms": waits[0], "median_ms": statistics.median(waits),
        "p90_ms": waits[int(len(waits) * 0.9) - 1], "max_ms": waits[-1],
    }
    lines = [
        "| 项 | 值 |", "|---|---|",
        f"| 成功 / 失败 | {len(waits)} / {failures} |",
        f"| 最小 / 中位 | {data['min_ms']:.1f} / {data['median_ms']:.1f} ms |",
        f"| P90 / **最大** | {data['p90_ms']:.1f} / **{data['max_ms']:.1f} ms** |",
        "",
        "> 最大等待时间才决定无人值守时的看门狗该设多长。",
    ]
    return lines, data


# --------------------------------------------------------------------- 主流程
@dataclass
class Budget:
    """把测到的开销折算成"一次 trial 大概要多久"。"""

    scpi_median_ms: float = 0.0
    transfer_s: float = 0.0
    trigger_median_ms: float = 0.0
    notes: list[str] = field(default_factory=list)

    def estimate(self, commands: int = 12) -> float:
        return (
            commands * self.scpi_median_ms / 1e3
            + self.transfer_s
            + self.trigger_median_ms / 1e3
        )


def run(args: argparse.Namespace) -> int:
    if args.fake:
        from .fake import FakeRigolTransport

        transport = FakeRigolTransport(memory_depth=args.depth, timebase_scale=args.timebase)
        target = "--fake"
    elif args.lan:
        transport = TcpTransport(args.lan, port=args.port)
        target = f"{args.lan}:{args.port}"
    else:
        print("必须给出 --lan / --fake 之一", file=sys.stderr)
        return 2

    sections: list[tuple[str, list[str]]] = []
    raw: dict = {"target": target, "started_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    budget = Budget()

    with transport:
        driver = RigolMHO(transport)
        ident = driver.identify()
        print(f"已连接 {target}  →  {ident.raw}", file=sys.stderr)

        # 先把原始设置读下来。之后无论哪个阶段抛异常,finally 都会还原 ——
        # 诊断中途崩溃却把仪器留在半路,比不测更糟。
        stale_errors = driver.drain_errors()
        if stale_errors:
            print(
                f"  ! 清除了 {len(stale_errors)} 条历史错误(最新:{stale_errors[-1]})",
                file=sys.stderr,
            )
        state = read_state(driver)
        raw["state"] = state
        raw["stale_errors"] = stale_errors

        counter = {"n": 0}

        def add(title: str, key: str, fn, *fargs, **fkwargs) -> None:
            counter["n"] += 1
            numbered = f"{counter['n']}. {title}"
            try:
                lines, data = fn(driver, *fargs, **fkwargs)
            except Exception as exc:  # noqa: BLE001 诊断工具:一个阶段失败不该拖垮整份报告
                lines = [f"**失败**:`{type(exc).__name__}` {exc}"]
                data = {"error": f"{type(exc).__name__}: {exc}"}
            sections.append((numbered, lines))
            raw[key] = data
            mark = "✗" if "error" in data else "✓"
            print(f"  {mark} {numbered}", file=sys.stderr)

        try:
            add("当前状态清单", "inventory", stage_inventory, state)
            add("SCPI 往返延迟", "scpi_latency", stage_scpi_latency)
            if "median_ms" in raw.get("scpi_latency", {}):
                budget.scpi_median_ms = raw["scpi_latency"]["median_ms"]

            add("波形传输速率", "transfer", stage_transfer)
            if args.transfer_scan:
                add("吞吐扫描", "transfer_scan", stage_transfer_scan)
            for key in ("RAW(存储深度)", "NORMal(屏上)"):
                if key in raw.get("transfer", {}):
                    budget.transfer_s += raw["transfer"][key]["seconds"]

            add("存储深度可选档位", "depth_scan", stage_depth_scan)
            if args.afg:
                # 探测方式必然会发一条该型号不支持的指令,仪器屏幕会弹出
                # "远程指令执行错误"。所以默认不做,需要时显式开启。
                add("内置 AFG", "afg", stage_afg)
            if args.match:
                add("通道匹配 CH1 vs CH2", "channel_match", stage_channel_match, args.freq)
            if args.noise:
                add("噪声本底", "noise", stage_noise)
            if args.trigger:
                add("触发等待时间", "trigger", stage_trigger, args.trigger)
                if "median_ms" in raw.get("trigger", {}):
                    budget.trigger_median_ms = raw["trigger"]["median_ms"]
        finally:
            try:
                problems = restore_state(driver, state)
            except Exception as exc:  # noqa: BLE001
                problems = [f"恢复过程本身出错:{type(exc).__name__}: {exc}"]
            if problems:
                restored = ["⚠️ 以下项目未能还原,**请人工检查仪器设置**:"] + [
                    f"- {item}" for item in problems
                ]
            else:
                restored = ["✅ 全部设置已按原值还原"]
            sections.append(("设置恢复确认", restored))
            raw["restore_problems"] = problems
            raw["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            print(f"  {restored[0]}", file=sys.stderr)

    est = budget.estimate()
    summary = [
        "| 项 | 值 |", "|---|---|",
        f"| SCPI 单次往返 | {budget.scpi_median_ms:.2f} ms |",
        f"| 读两条波形 | {budget.transfer_s * 1e3:.1f} ms |",
        f"| 等触发 | {budget.trigger_median_ms:.1f} ms(未测则为 0) |",
        f"| **单次 trial 估算** | **约 {est:.2f} s** |",
        f"| 一晚 8 小时可跑 | **约 {int(8 * 3600 / est) if est > 0 else 0} 次** |",
    ]
    sections.append(("试验开销估算", summary))
    raw["budget"] = {"estimated_trial_s": est}

    report = [
        "# 示波器表征报告",
        "",
        f"- 时间:{raw['started_at']}",
        f"- 目标:`{target}`",
        f"- 型号 / 固件 / 序列号:`{ident.model}` / `{ident.firmware}` / `{ident.serial}`",
        f"- 主机:{platform.system()} {platform.release()}",
        "",
    ]
    for title, lines in sections:
        report.append(f"## {title}")
        report.append("")
        report.extend(lines)
        report.append("")
    text = "\n".join(report)

    print(text)
    out_dir = Path(args.out) / time.strftime("%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.md").write_text(text, encoding="utf-8")
    (out_dir / "raw.json").write_text(
        json.dumps(raw, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"\n---\n已保存:{out_dir}/report.md、raw.json", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="scope-characterize",
        description="示波器表征:一次跑完摸透这台机器所需的可自动化项目",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--lan", metavar="HOST", help="LAN 地址")
    p.add_argument("--port", type=int, default=5555, help="SCPI raw socket 端口")
    p.add_argument("--fake", action="store_true", help="用假示波器自检")
    p.add_argument("--depth", type=int, default=100_000, help="--fake 时的存储深度")
    p.add_argument("--timebase", type=float, default=1e-3, help="--fake 时的时基")
    p.add_argument("--freq", type=float, default=1_000.0, help="激励频率 Hz")
    p.add_argument("--match", action="store_true",
                   help="测通道匹配(需要 BNC 三通把同一信号送入 CH1 与 CH2)")
    p.add_argument("--noise", action="store_true",
                   help="测噪声本底(需要输入端短接或接 50 Ω 端接)")
    p.add_argument("--trigger", type=int, metavar="N", default=0,
                   help="做 N 次单次采集统计触发等待(需要持续激励信号)")
    p.add_argument("--afg", action="store_true",
                   help="探测内置 AFG(会故意触发一次仪器错误提示,默认跳过)")
    p.add_argument("--transfer-scan", action="store_true",
                   help="扫描不同记录长度/分块大小的吞吐,找最快的工作点")
    p.add_argument("--out", default="data/characterize", help="报告输出目录")
    args = p.parse_args(argv)
    try:
        return run(args)
    except SettingMismatch as exc:
        print(f"设置未生效:{exc}", file=sys.stderr)
        return 3
    except AfeLabError as exc:
        print(f"通信失败:{exc}", file=sys.stderr)
        return 4
