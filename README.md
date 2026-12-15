# scpikit

Dependency-free Python drivers for lab instruments over SCPI, with a simulated
instrument for offline testing.

Currently supports the **RIGOL MHO954** oscilloscope over LAN (SCPI raw socket,
port 5555), together with waveform feature extraction and a compressed CSV data
store. LAN only: every instrument on the bench has an Ethernet port, so a single
switch covers all of them.

The bench also uses a **Siglent SDG3162X** signal generator (2 channels, 160 MHz,
16-bit, THD 0.075% at 10 Hz-20 kHz) and a **RIGOL DP2031** triple-output power
supply (32 V/3 A, 32 V/3 A, 6 V/5 A). All three instruments offer LAN, so a single switch puts the whole bench
on the network; note that the generator speaks a different SCPI dialect
(comma-separated key/value pairs, port 5025) from the two RIGOL units.

Nothing outside the Python standard library is required. Python 3.10+.

## Quick start

```bash
# Full pipeline, no hardware needed
python3 scripts/scope_probe.py --fake --capture

# Find the bench first: addresses are DHCP leases, they change
python3 scripts/find_bench.py

# Then check it read-only: who is using it, any stale errors, is it sane
python3 scripts/bench_probe.py

# Then run against whatever it found
python3 scripts/bench_demo.py --mirror

# Or name an instrument explicitly
python3 scripts/scope_probe.py --lan 192.168.1.2 --capture --freq 1000

# Tests
python3 -m unittest discover -s tests -v
```

**Never hard-code an instrument address.** The bench router hands out DHCP leases,
so an instrument's IP changes when it is power-cycled, when a lease expires, or when
the router is swapped — and both RIGOL units answer on port 5555, so an address does
not even tell you which instrument you are talking to. `scpikit.discover` scans the
subnet, asks each responder for `*IDN?`, and classifies it by **model**:

```python
from scpikit.discover import resolve_bench
addresses, found = resolve_bench({"scope": "auto", "generator": "auto", "psu": "auto"})
addresses["scope"]        # ('192.168.1.2', 5555)
```

Every experiment script (`bench_demo.py`, `deep_capture.py`, `trial_demo.py`) defaults
to `--scope auto --gen auto`; a missing instrument raises with a message saying what
was scanned and how to override it, and `scripts/find_bench.py` reports before a
session starts (exit code 0 = all three found, 1 = one missing, 2 = none).

`find_bench.py` answers "who is at which address"; **`bench_probe.py` answers "can the
bench be used right now"** — and it is strictly read-only: no setting is changed, no
output is switched, no acquisition is started (a test asserts that every command it
sends is a query). That matters because the bench is often in use by someone else. It
measures each instrument's round-trip latency, drains and reports the accumulated error
queue, prints the current scope settings and every channel's setpoint against its
measurement, and says out loud when an output is still on:

```
占用状态
  ⚠ 输出还开着:发生器 CH1
    台架正在被使用。本脚本只读,没有改动任何输出。
```

In code: `scpikit.diagnostics.bench_health(scope, generator, psu)` returns a
`BenchReport` (`ok`, `busy`, `problems`, per-instrument `readings`).

`--capture` prints one line per acquisition, which is all a human needs to see
that data is flowing:

```
[trial] ch=1,2 scale=0.5V/div tb=0.001s/div depth=100000 fs=10.000MSa/s pts=100000 \
  | gain=4.0000 (+12.04dB) phase=+0.0deg THD=0.00% Vin=200.0mVpk Vout=800.0mVpk | valid | 0.11s
```

## Layout

```
src/scpikit/
  errors.py            exception types, one readable reason each
  discover.py          find the instruments: subnet scan + *IDN? classification
  diagnostics.py       read-only bench health check: latency, stale errors, occupancy
  waveform.py          model-agnostic Waveform / Preamble structures
  features.py          tone projection, gain, phase, THD, clipping, -3 dB point
  bench.py             trial orchestration: config whitelist, budget, atomic trial
  store.py             CSV.gz + manifest.jsonl data store and replay reader
  transport/           one SCPI session: base / tcp (LAN raw socket)
  instruments/         one subdirectory per device class, one file per model
    base.py            Identity and the Instrument contract
    scope/             MHO954 driver, simulated instrument, CLI probe, SCPI notes
    generator/         SDG3162X driver and simulated instrument
    psu/               DP2031 driver and simulated instrument
scripts/               runnable without installing (probes, verification, demos)
tests/                 169 tests, all against simulated instruments
```

Adding another oscilloscope model means adding one adapter file under
`instruments/scope/`; nothing else moves.

## Documentation

Written in Chinese; updated in place, each ending with a changelog.

- [TOAGENT](docs/TOAGENT.md) — written for the **agent** that runs experiments: the bench API
  and its units, record/feature fields, the validity rules and what to do when they fail, the
  raw-SCPI escape hatch with its four rules, and the probe protocol for subsystems the
  automatic interface does not cover (FFT/math, filters, measurements).
- [仪器参数](docs/仪器参数.md) — instrument capabilities, sample-rate and memory-depth
  relations, voltage coding, preamble semantics, and the parameters this project uses.
- [排错](docs/排错.md) — failure modes, symptom first: stale waveforms, autoscale,
  12-bit decoding, clipping, stale waveform buffers, transport choice.
- [已知限制](docs/已知限制.md) — what this library does not do, where it has not been
  validated, and which assumptions the measurements rest on.
- [MHO954 SCPI notes](src/scpikit/instruments/scope/scpi_notes.md) — raw command list
  for this model, kept next to its driver.

## Trial orchestration

`scpikit.bench` turns "configure, measure, decide if the result is trustworthy,
record it" into a single atomic call. It exists because letting an agent compose
its own sequence produces log records where the configuration and the measurement
disagree — which makes any later comparison meaningless.

```python
from scpikit.bench import Bench, TrialConfig, Stimulus, Acquisition, Bias

bench = Bench(scope, generator, psu, store)      # drivers already connected
record = bench.run_trial(TrialConfig(
    stimulus=Stimulus(freq_hz=1_000, amplitude_vpp=0.2),
    acquisition=Acquisition(channels=(1, 2), memory_depth=10_000),
    bias=Bias(channel=1, voltage=3.3, current=0.1),
    hardware={"gain_code": 4},                   # set externally; recorded verbatim
))
record.valid, record.features["gain"]
```

Notes on the contract:

- **Validation lives in code**, not in documentation. An illegal configuration is
  rejected with the legal range attached, and it does not consume experiment budget.
- **Only semantic parameters are exposed** (`freq_hz`, not `:SOURce1:FREQ`). Raw SCPI
  never reaches the caller, so the whitelist cannot be bypassed.
- **`hardware` is recorded, not executed.** Circuit-side settings are applied through an
  interface owned by the hardware/embedded workstream; this layer records what was claimed
  so configuration and measurement stay traceable.
- **Validity is decided per channel, in code.** A trial is marked `valid=False` with a reason
  when the excitation or the output has no signal (< 1 mV), when either channel occupies less
  than 1% of the vertical range, on range-boundary clipping or a flat top, or when the record
  covers fewer than two periods. Passing these checks is necessary, not sufficient: they
  exclude known silent failures, they do not prove the number right.
- **Outputs are switched off in `finally`**, whatever happens.
- `Budget(max_trials=..., max_wallclock_s=...)` implements the "same machine time"
  fairness rule.

Two entry points:

| Call | Does |
|---|---|
| `bench.run_trial(config)` | validate → apply → acquire → analyse → record(原子) |
| `bench.apply_config(config)` | **only applies, no measurement** — for debugging or pairing with the hardware workstream |
| `bench.config_space()` | what may be changed, with ranges |

`apply_config(config, enable_output=False)` leaves all outputs off — use it when the wiring
is not yet known.

Run one (or N) trial from the shell:

```bash
python3 scripts/trial_demo.py --mirror --bias-voltage 3.3 --repeat 5   # --scope/--gen default to auto
```

## Demo

`scripts/bench_demo.py` runs the whole story in six fixed beats, short enough to
present: connect the three instruments, show the configuration space, sweep four
operating points, print one full trial record, show an illegal configuration being
rejected, and leave every output off.

```bash
python3 scripts/bench_demo.py --fake --mirror   # rehearse with simulated instruments
python3 scripts/bench_demo.py --mirror          # real bench, loopback wiring
```

`--mirror` says two BNC cables are fitted, so the same stimulus reaches both scope
channels and the measured gain should be ~1.000. With one cable, leave the flag off:
the trials then come back `INVALID` with a reason instead of a plausible number, and
the demo says so out loud — that beat is deliberate, it is the cheapest way to show
what the validity checks are for.

## Data on disk

Every trial keeps its waveform at **full resolution** — no decimation, no downsampling:

```
<root>/manifest.jsonl                    one JSON line per trial (the index)
<root>/<exp_id>/<trial_id>.csv.gz        time_s, ch1_v, ch2_v …  (gzip'd CSV)
<root>/<exp_id>/<trial_id>.meta.json     config, instrument snapshots, features, validity
```

The CSV header carries `sample_rate_hz`, `points`, `channels`, `valid` and the full
`config_json`, so a file is self-describing when read outside this library. Cost measured
on this machine: 1 Mpts × 2 channels ≈ 9 MB gzipped, 7 s to write. At 25 Mpts that
extrapolates to ~300 MB and ~3 minutes per trial — see
[已知限制](docs/已知限制.md) before running deep records in a loop.

Statistics over a stored trial are computed by streaming, so memory stays flat no matter
how many points the file holds (the in-memory readers do not: `read_csv()` builds Python
lists):

```bash
python3 scripts/waveform_stats.py data/demo              # mean / std / peak-to-peak per channel
python3 scripts/waveform_stats.py data/demo --json       # machine readable
```

The same numbers are available as a function: `scpikit.store.channel_stats(path)` returns
`ChannelStats` records (mean, std, min, max, peak-to-peak, RMS, AC RMS). This is kept out
of `meta.json` on purpose — that schema is the contract with the agent and evaluation
modules and this release does not change it.

## Transfer profiling

`scripts/transfer_probe.py` measures **where the seconds go** when a deep record is read
back. It exists because a 25 Mpts trial on this bench spent ~90 s in the data path
(55 s attributed to the instrument writing its own storage, 35 s to the LAN transfer) and
we could not tell whether that was bandwidth or round trips.

With the driver's 100k-point chunking, 25 Mpts is 250 blocks per channel × 2 = 500 blocks
of three commands each. If one block costs ~70 ms, that alone is 35 s — which would mean
the bottleneck is the *number* of round trips, not the wire, and a bigger chunk fixes it
without any hardware change. The script settles this by measurement:

| Measures | How it reads |
|---|---|
| command round-trip latency | median of 20 queries, the floor for any per-block cost |
| first-touch delay | after `:STOP`, read 1,000 points — tens of seconds here would mean a one-off internal staging step |
| per-block fixed cost | 10 blocks of 1,000 points (20 KB total, so the time is almost pure overhead) |
| chunk sweep | same 2 Mpts window read with 100k/250k/500k/1M/2M blocks, fitted as `t = a + bytes / BW` |
| full comparison | 25 Mpts × 2 channels with the current 100k chunking versus the best chunk found |
| `:SAVE:` path | `:SAVE:MEMory:WAVeform C:/…bin` — the scope writing the whole record itself, timed |
| SMB presence | `:SAVe:SMB:CONState?` — whether this firmware has the network-share subsystem |
| concurrency | whether a second TCP connection to the scope is accepted (parallel channel reads) |

```bash
python3 scripts/transfer_probe.py            # full run, about 3 minutes
python3 scripts/transfer_probe.py --quick    # skip the full 25 Mpts reads, about 1 minute
python3 scripts/transfer_probe.py --fake     # rehearse the flow against the simulated scope
```

The stimulus is **not** touched by default — the generator and PSU outputs stay off, so
the script is safe to run while something is still wired to the board (pass
`--with-stimulus` to drive 0.2 Vpp). Scope settings it changes are restored afterwards.
From the fitted `a` and `BW` the report predicts the total time for other chunk sizes and
other link speeds, which is what decides "is a faster physical link worth it, or is the
chunk size the real lever?".

## AI-generated content

This repository's code and documentation were largely written by an AI coding
assistant (DeepSeek) under human direction and review. Read before trusting:
validate behaviour against real hardware before relying on it in any
safety-relevant setup.

## License

[MIT](LICENSE) © 2026 Littlebanbrick
