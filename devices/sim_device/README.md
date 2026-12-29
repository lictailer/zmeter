# sim_device

## Purpose and status

`sim_device` is the built-in **declarative** mock device (ADR 004, v2 phase 1). It is the reference for writing a device with the declarative device SDK (`zcore.devices`) and replaces the legacy `mockDevice` at the end of v2 phase 5 (ADR 003).

Its registry ID is `sim_device`. It is registered through `zui.bridge.registration.declarative_registration`, so the old core (registry, `DeviceManager`, `MainWindow` discovery, router, setup capture) uses it through the bridge facade, and its panel is the generated `AutoPanel` (`BridgeWidget`). No vendor driver or instrument is involved; any non-empty address is accepted, for example `SIM::INSTR`. The shipped workbook has no `sim_device` row (it is frozen); to try the device, add a row to your local workbook copy with driver `sim_device` and address `SIM::INSTR`.

| File | Role |
| --- | --- |
| `simulator.py` | The simulated instrument (`MockDeviceSimulator`). Shared with `mockDevice`, which imports it from here until it is removed (ADR 003 transition interface). Pure Python. |
| `driver.py` | `SimDriver`: the hardware layer, plain methods over the simulator plus the extras below. |
| `sim_device.py` | `SimDevice`: the declaration. |
| `tests/` | Qt-free driver and Runner tests, and offscreen panel tests. |

## Declarations

| Name | Kind | Behavior |
| --- | --- | --- |
| `channel_A`, `channel_B` | scan control and readout, V, limits -10 to 10 | Direct write; read adds 1 mV Gaussian noise (seeded) |
| `ramp_channel_A`, `ramp_channel_B` | scan control and readout, V, limits -10 to 10, `Ramp(rate=10, interval=0.01)` | The Runner writes the channel in 0.1 V steps every 10 ms (10 V/s, the speed of the mock's 0.01 V per 1 ms). Read returns the noise-free setpoint |
| `random_channel` | scan readout | Pseudo-random value, mean 0, sigma 1 (seeded) |
| `spectrum` | array, (`pixel`,), 64 points, `counts` | Peak at 516 + `channel_A` nm on a 500 to 531.5 nm axis (axis values declared) |
| `frame` | array, (`row`, `column`), 8 x 12, `counts` | Gaussian spot moved in columns by `channel_A` and in rows by `channel_B` |
| `fail_after` | panel, int 0 to 1 000 000 | The Nth next channel or array operation fails once; 0 = off |
| `random_failure` | panel, float 0 to 1 | Probability that a channel or array operation fails; 0 = off |
| `gain` | `Choice` x1 / x10 / x100, snapshot | Scales `X` and `Y` |
| `output_enabled` | bool, `safe=False` | `X` and `Y` read 0 while off. Disconnect, program close and a scan Stop keep it as it is; only the Runner's force stop (`Runner.force_stop()`, the Stop button of a long action, which this device does not have) writes the safe value |
| `offset` | float V, `unlimited(...)` | Added to `X`; the Runner logs the unlimited warning at connect |
| `outputs` (`X`, `Y`) | `MultiParameter`, scan readouts | `X = gain * A + offset`, `Y = gain * B` from the setpoints |
| `temperature` | scan readout, snapshot, `poll=1.0`, `Stable(0.05 K, 0.5 s, 30 s)` | Approaches `temperature_setpoint` with a 1 s time constant (starts at 295 K) |
| `temperature_setpoint` | panel, K, limits 1.5 to 400 | Setpoint of the simulated cryostat |
| `reset()` | standard action | Channels 0, faults off, extras to defaults, command log cleared |
| `identify = "idn"`, `identity_contains = "SimDevice"` | verified connection ([ADR 005](../../documents/decisions/005-device-setup-and-json-config.md)) | Answers `ZMeter,SimDevice,<address>,1.0`. Fault switches in the address: one containing `WRONG` answers like a Keithley (the connect fails as "wrong instrument" unless Connect anyway is used), one containing `NOREPLY` raises a timeout |

Scan channels are therefore the mock's (`channel_A`, `channel_B`, `ramp_channel_A`, `ramp_channel_B`, `random_channel`, `spectrum`, `frame`) plus the readouts `ramp_channel_A`, `ramp_channel_B`, `gain`, `X`, `Y` and `temperature`. The simulator's range rejection is not exposed: the declared limits already refuse an out-of-range value before the simulator sees it.

The extras (amplifier, cryostat, setpoints) draw no random numbers and do not count as simulator operations, so they never change the measurement sequence or a fail-after count.

## Same seed, same data

`SimDriver()` builds the simulator with seed 12345, the same as `mockDevice`, so the same sequence of writes and reads gives the same values. One difference: after connect the Runner reads every parameter once (not arrays), which draws three random numbers (`channel_A`, `channel_B`, `random_channel`). A test that compares both devices calls `simulator.reseed(seed)` on each after connecting.

## Differences from mockDevice

- Ramps are run by the Runner, not by the simulator: Stop in the panel cancels a ramp; a scan Stop halts it where it is and keeps the outputs.
- Limits (-10 to 10 V) are always enforced by the Runner, not only when range rejection is on.
- Setters return `None` through the bridge facade (ADR 004); the mock's returned the written value.

## Safe use and validation

```powershell
python -B -m unittest discover -s devices/sim_device/tests -p "test_*.py" -v
```

Hardware: none. The tests use the in-process simulator and set Qt offscreen. See [device_contract.md](../../documents/device_contract.md), [ADR 004](../../documents/decisions/004-declarative-device-sdk.md) and [testing.md](../../documents/testing.md).
