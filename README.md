# scpikit

Dependency-free Python drivers for lab instruments over SCPI, with a simulated
instrument for offline testing.

Currently supports the **RIGOL MHO954** oscilloscope over LAN (raw socket, port
5555) or USB (USBTMC), together with waveform feature extraction and a
compressed CSV data store. Signal generator and programmable power supply
drivers will follow the same layout once hardware is selected.

Nothing outside the Python standard library is required. Python 3.10+.

## Quick start

```bash
# Full pipeline, no hardware needed
python3 scripts/scope_probe.py --fake --capture

# Real instrument
python3 scripts/scope_probe.py --lan 192.168.1.50 --capture --freq 1000
python3 scripts/scope_probe.py --usb /dev/usbtmc1 --capture --freq 1000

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
  transport/           one SCPI session: base / tcp (LAN) / usbtmc (USB)
  instruments/         one subdirectory per device class, one file per model
    base.py            Identity and the Instrument contract
    scope/             MHO954 driver, simulated instrument, CLI probe, SCPI notes
scripts/scope_probe.py runnable without installing
tests/                 33 tests, all against the simulated instrument
```

Adding another oscilloscope model means adding one adapter file under
`instruments/scope/`; nothing else moves.

## Documentation

- [Troubleshooting and known pitfalls](docs/troubleshooting.md) — stale
  waveforms, memory depth, 12-bit decoding, autoscale, clipping, USBTMC
  quirks, and why LAN is chosen despite having lower bandwidth than USB.
- [MHO954 SCPI notes](src/scpikit/instruments/scope/scpi_notes.md) — command
  list and preamble semantics for this model.

## AI-generated content

This repository's code and documentation were largely written by an AI coding
assistant (DeepSeek) under human direction and review. Read before trusting:
validate behaviour against real hardware before relying on it in any
safety-relevant setup.

## License

[MIT](LICENSE) © 2026 Littlebanbrick
