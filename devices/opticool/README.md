# Quantum Design OptiCool

## Purpose and status

This package controls a Quantum Design OptiCool through the vendor .NET `QDInstrument.dll`. It provides temperature and magnetic-field set/read operations plus optional waits for stable/holding status. It is a startup-only registered real-hardware integration with no production simulator or fake .NET backend.

Importing or constructing the panel does not load the vendor runtime. Each Connect attempt loads the DLL from the retained fixed path `C:\QdOptiCool\LabVIEW\QDInstrument.dll`, waits the established one second, and then creates the vendor objects. A failed attempt clears partial state, remains disconnected, and can be retried from the panel. The September environment file includes Python.NET for `clr` and .NET interoperation. The Windows .NET runtime and the vendor DLL providing `QuantumDesign` must still be supplied separately.

## Scan channels

| Channel | Direction | Unit |
| --- | --- | --- |
| `temperature` | get/set | kelvin |
| `temperature_stable` | set | kelvin; set then wait |
| `field` | get/set | tesla at the logic boundary |
| `field_stable` | set | tesla; set then wait |

The vendor field interface uses gauss, and logic converts to/from tesla with a factor of 10,000. Temperature hardware defaults to a rate of 20 in vendor units; field defaults to 150 in vendor units.

The hardware prints a warning for temperatures outside 1.5–350 K but still sends the command. Therefore this check is not a safety limit. Enforce approved temperature, field, and ramp-rate bounds in validated configuration before use.

## Stable waits and lifecycle

Field wait finishes when the vendor status is `Holding` and the readback is within 0.002 T of the target, both for 1 s without a break. Temperature wait finishes when the status is `Stable` and the readback is within 0.05 K or 0.5 % of the target (the larger one), both for 1 s; a 50-sample standard deviation below 0.0001 K also finishes it, but only inside that range. The readback check is needed because the status can still describe the previous setpoint right after a set command.

If the status stays settled away from the target for 60 s, for example because the command was refused, the wait raises an error, which stops a running scan. A user abort ends either wait. There is no overall timeout: a temperature that never enters the range and never reports `Stable` waits until abort. The limits are constants at the top of `opticool_logic.py`.

The widget runs jobs in a `QThread` and exposes an abort button for stable waits; the manager maps that abort request to force-stop. There are no `start_scan` or `stop_scan` hooks. `terminate_dev` waits up to two seconds and then disconnects; it does not guarantee a long wait has stopped. These are accepted registration limitations.

Agents must not load/use the vendor API to connect, set temperature/field, wait, read, abort, or disconnect. Before enabling, the user must review limits, units, approach modes, timeout/abort behavior, and shutdown. See [hardware_safety.md](../../documents/hardware_safety.md).

## Validation

Hardware-independent syntax check: `python -B -m py_compile devices/opticool/opticool_hardware.py devices/opticool/opticool_logic.py devices/opticool/opticool_main.py`. It does not prove that pythonnet or the vendor DLL can load.

**User-executed hardware test:** with the OptiCool in a known safe state, confirm the vendor application and emergency procedures; connect and read temperature/field without changing them; set each target equal to its current readback; exercise and abort both stable-wait paths; check that each stable wait ends only after the ramp, once at the highest field normally used, and increase `FIELD_TOLERANCE_T` if a correct field is reported as "not at the target"; make only lab-approved small temperature and field changes inside configured rate/limit bounds; terminate; and verify the instrument remains in the intended holding state. Do not use the current software warning as a temperature interlock.
