"""Search: list what is plugged in, for the Device Manager's address dropdowns
(ADR 005, decision 4 as amended on 2026-12-09).

Search **lists only**. It opens no VISA session and no COM port and sends no
command to any instrument (no ``*IDN?``); Connect checks which instrument
answers. It runs only when the operator clicks Search, off the GUI thread.

Four listings, each independent:

* VISA resources through the shared VISA runtime, the same call as the
  Refresh VISA button (``VisaRuntime.list_resources``).
* COM ports through pyserial's port list, which reads the operating system's
  device list and opens no port (opening one resets an Arduino).
* Kinesis serials through the Kinesis device list (``TLI_BuildDeviceList`` and
  ``TLI_GetDeviceListExt``, the list a K10CR1 connect already builds). The
  serial's prefix is the device type (55 = K10CR1, 103 = BBD30x).
* NI-DAQmx devices with their product type, from ``nidaqmx``'s system list.

A kind whose library is missing is skipped with one log line, and a listing
that fails or does not finish within its time limit is reported; the other
kinds still list. Every listing is injectable, so tests never touch a real
library (hardware_safety.md).
"""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from zcore.device_config import FoundAddress, SearchResult

LISTING_TIMEOUT_S = 10.0
KINESIS_LIST_BUFFER = 4096
# Serialises the Kinesis device-list build with K10CR1 connects
# (k10cr1_logic.K10CR1Logic.DEVICE_MANAGER_COMPONENT).
KINESIS_DEVICE_LIST_COMPONENT = "k10cr1-native-integrated-stepper"

Lister = Callable[[], Iterable[FoundAddress]]


class ListingUnavailable(Exception):
    """A kind cannot be listed on this PC (library or driver missing)."""


# --- the four listings -------------------------------------------------------


def _usb_text(vid, pid) -> str:
    if vid is None or pid is None:
        return ""
    return f"USB {int(vid):04X}:{int(pid):04X}"


def list_visa(runtime_services) -> tuple[FoundAddress, ...]:
    visa = getattr(runtime_services, "visa", None)
    if visa is None:
        raise ListingUnavailable("no shared VISA runtime")
    try:
        resources = visa.list_resources("?*::INSTR")
    except ModuleNotFoundError as exc:
        raise ListingUnavailable(f"PyVISA is not installed ({exc})") from None
    found = []
    for address in resources:
        description = ""
        parts = str(address).split("::")
        if str(address).upper().startswith("USB") and len(parts) >= 3:
            description = f"USB {parts[1]}:{parts[2]}"
        found.append(FoundAddress("visa", str(address), description))
    return tuple(found)


def list_com_ports(comports: Callable[[], Iterable] | None = None) -> tuple[FoundAddress, ...]:
    if comports is None:
        try:
            from serial.tools import list_ports
        except ModuleNotFoundError as exc:
            raise ListingUnavailable(f"pyserial is not installed ({exc})") from None
        comports = list_ports.comports
    found = []
    for port in comports():
        device = str(getattr(port, "device", "") or "").strip()
        if not device:
            continue
        details = [text for text in (str(getattr(port, "description", "") or "").strip(),) if text and text != device and text.lower() != "n/a"]
        usb = _usb_text(getattr(port, "vid", None), getattr(port, "pid", None))
        if usb:
            details.append(usb)
        serial_number = str(getattr(port, "serial_number", "") or "").strip()
        if serial_number:
            details.append(f"serial {serial_number}")
        found.append(FoundAddress("com_port", device, ", ".join(details)))
    return tuple(sorted(found, key=lambda item: _port_order(item.address)))


def _port_order(name: str):
    digits = "".join(ch for ch in name if ch.isdigit())
    return (name.rstrip("0123456789").upper(), int(digits) if digits else -1, name)


def list_kinesis(runtime_services, *, platform: str | None = None) -> tuple[FoundAddress, ...]:
    if (platform or sys.platform) != "win32":
        raise ListingUnavailable("the Kinesis libraries run on Windows only")
    kinesis = getattr(runtime_services, "kinesis", None)
    if kinesis is None:
        raise ListingUnavailable("no shared Kinesis runtime")
    import ctypes

    diagnostics = getattr(kinesis, "diagnostics", {}) or {}
    if diagnostics.get("failed"):
        raise ListingUnavailable(
            "the Kinesis libraries failed to load earlier; close ZMeter and start it again "
            f"({diagnostics['failed']})"
        )
    native = getattr(kinesis, "NATIVE_COMPONENTS", {}).get("k10cr1")
    runtime_dir = getattr(kinesis, "runtime_dir", None)
    if native is None or runtime_dir is None or not (runtime_dir / native).is_file():
        # Checked first: a failed load would mark the shared runtime failed.
        raise ListingUnavailable("the Kinesis native library is not in the vendor folder")
    try:
        library = kinesis.load_native("k10cr1")
    except Exception as exc:
        raise ListingUnavailable(f"the Kinesis library could not be loaded ({exc})") from None
    build = library.TLI_BuildDeviceList
    build.restype = ctypes.c_short
    get_list = library.TLI_GetDeviceListExt
    get_list.restype = ctypes.c_short
    get_list.argtypes = [ctypes.POINTER(ctypes.c_char), ctypes.c_uint32]

    def build_list():
        code = int(build())
        if code != 0:
            raise RuntimeError(f"TLI_BuildDeviceList returned {code}")

    kinesis.refresh_device_manager(KINESIS_DEVICE_LIST_COMPONENT, build_list)
    buffer = ctypes.create_string_buffer(KINESIS_LIST_BUFFER)
    code = int(get_list(buffer, KINESIS_LIST_BUFFER))
    if code != 0:
        raise RuntimeError(f"TLI_GetDeviceListExt returned {code}")
    return kinesis_serials(buffer.value.decode(errors="replace"))


# Serial prefixes of the Thorlabs devices ZMeter drives.
KINESIS_TYPES = {"55": "K10CR1", "103": "BBD30x"}


def _kinesis_type(serial: str) -> str:
    for prefix, name in sorted(KINESIS_TYPES.items(), key=lambda item: -len(item[0])):
        if serial.startswith(prefix):
            return name
    return "Thorlabs device"


def kinesis_serials(text: str) -> tuple[FoundAddress, ...]:
    """The serials of a Kinesis device list text (comma separated)."""
    found = []
    for serial in str(text).replace("\x00", "").split(","):
        serial = serial.strip()
        if serial and serial not in (item.address for item in found):
            found.append(FoundAddress("kinesis_serial", serial, _kinesis_type(serial)))
    return tuple(found)


def list_ni_devices(system: Callable[[], object] | None = None) -> tuple[FoundAddress, ...]:
    if system is None:
        try:
            import nidaqmx.system
        except ModuleNotFoundError as exc:
            raise ListingUnavailable(f"nidaqmx is not installed ({exc})") from None

        def system():
            return nidaqmx.system.System.local()

    try:
        devices = list(system().devices)
    except ListingUnavailable:
        raise
    except Exception as exc:
        name = type(exc).__name__
        if "NotFound" in name or "DaqNotSupported" in name or isinstance(exc, (OSError, ImportError)):
            raise ListingUnavailable(f"the NI-DAQmx driver is not available ({exc})") from None
        raise
    found = []
    for device in devices:
        product = str(getattr(device, "product_type", "") or "")
        found.append(FoundAddress("ni_device", str(device.name), product, product=product))
    return tuple(found)


# --- running a search --------------------------------------------------------


@dataclass(frozen=True)
class Listing:
    kind: str
    label: str
    run: Lister


class InstrumentSearch:
    """One Search click: run every listing and collect the result.

    ``__call__`` blocks (call it off the GUI thread) and never raises. Each
    listing runs in its own thread with ``timeout_s``; one that does not
    finish is reported and left behind, so a stuck vendor library cannot
    hold the window.
    """

    def __init__(self, runtime_services=None, *, listings: Iterable[Listing] | None = None,
                 timeout_s: float = LISTING_TIMEOUT_S, clock: Callable[[], float] = time.time):
        if listings is None:
            listings = (
                Listing("visa", "VISA", lambda: list_visa(runtime_services)),
                Listing("com_port", "COM ports", list_com_ports),
                Listing("kinesis_serial", "Kinesis", lambda: list_kinesis(runtime_services)),
                Listing("ni_device", "NI-DAQmx", list_ni_devices),
            )
        self.listings = tuple(listings)
        self.timeout_s = float(timeout_s)
        self._clock = clock

    def __call__(self) -> SearchResult:
        outcomes: dict[int, tuple[str, object]] = {}
        threads = []
        for index, listing in enumerate(self.listings):
            thread = threading.Thread(
                target=self._run_one, args=(listing, index, outcomes),
                name=f"zmeter-search-{listing.kind}", daemon=True,
            )
            thread.start()
            threads.append(thread)
        deadline = time.monotonic() + self.timeout_s
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        found: list[FoundAddress] = []
        lines: list[tuple[str, str]] = []
        for index, listing in enumerate(self.listings):
            outcome = outcomes.get(index)
            if outcome is None:
                lines.append(("warning", f"{listing.label}: did not finish within {self.timeout_s:g} s; skipped"))
                continue
            status, value = outcome
            if status == "ok":
                items = [item for item in value if isinstance(item, FoundAddress)]
                found.extend(items)
                names = ", ".join(item.address for item in items) or "nothing"
                lines.append(("info", f"{listing.label}: {len(items)} found ({names})"))
            elif status == "unavailable":
                lines.append(("info", f"{listing.label}: skipped, {value}"))
            else:
                lines.append(("warning", f"{listing.label}: listing failed: {value}"))
        return SearchResult(tuple(found), tuple(lines), self._clock())

    @staticmethod
    def _run_one(listing: Listing, index: int, outcomes: dict) -> None:
        try:
            value = tuple(listing.run())
        except ListingUnavailable as exc:
            outcomes[index] = ("unavailable", str(exc))
        except Exception as exc:  # noqa: BLE001 - reported, never raised
            outcomes[index] = ("failed", f"{type(exc).__name__}: {exc}")
        else:
            outcomes[index] = ("ok", value)
