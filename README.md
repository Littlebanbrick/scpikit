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

# Real instrument
python3 scripts/scope_probe.py --lan 192.168.1.50 --capture --freq 1000

# Find an instrument without knowing its IP
python3 scripts/scope_probe.py --scan 192.168.1.

# Tests
python3 -m unittest discover -s tests -v
```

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
  waveform.py          model-agnostic Waveform / Preamble structures
  features.py          tone projection, gain, phase, THD, clipping, -3 dB point
  store.py             CSV.gz + manifest.jsonl data store and replay reader
  transport/           one SCPI session: base / tcp (LAN raw socket)
  instruments/         one subdirectory per device class, one file per model
    base.py            Identity and the Instrument contract
    scope/             MHO954 driver, simulated instrument, CLI probe, SCPI notes
    generator/         SDG3162X driver and simulated instrument
                       (psu/ to follow for the DP2031)
scripts/scope_probe.py runnable without installing
tests/                 58 tests, all against simulated instruments
```

Adding another oscilloscope model means adding one adapter file under
`instruments/scope/`; nothing else moves.

## Documentation

Written in Chinese; updated in place, each ending with a changelog.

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
- **Outputs are switched off in `finally`**, whatever happens.
- `Budget(max_trials=..., max_wallclock_s=...)` implements the "same machine time"
  fairness rule.

Run one (or N) trial from the shell:

```bash
python3 scripts/trial_demo.py --scope 192.168.1.2 --gen 192.168.1.123 \
    --psu 192.168.1.171 --bias-voltage 3.3 --repeat 5
```

## AI-generated content

This repository's code and documentation were largely written by an AI coding
assistant (DeepSeek) under human direction and review. Read before trusting:
validate behaviour against real hardware before relying on it in any
safety-relevant setup.

## License

[MIT](LICENSE) © 2026 Littlebanbrick
