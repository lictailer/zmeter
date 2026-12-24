"""A VISA runtime for tests that build real VISA panels (sr860, sr830,
keithley24xx, hp34401a).

Until 2026-12-23 those panels listed VISA resources by themselves when they
were built (``VisaResourceRefresh``); now they list only when Refresh VISA is
pressed. With a real ``RuntimeServices()`` a listing reaches
``pyvisa.ResourceManager()``: on a PC with NI-VISA installed it can open the
real VISA library, and on 2026-12-11 its creation never returned and hung the
Windows test run. Tests keep using this runtime, so no test can reach the
VISA library. It lists nothing and opens nothing.
"""

from __future__ import annotations

from core.shared_runtime import RuntimeServices
from core.shared_runtime.visa import VisaRuntime


class OfflineVisaManager:
    """Stands in for ``pyvisa.ResourceManager``: no resources, no sessions."""

    def __init__(self) -> None:
        self.list_calls: list[str] = []
        self.closed = False

    def list_resources(self, query: str = "?*::INSTR") -> tuple[str, ...]:
        self.list_calls.append(query)
        return ()

    def open_resource(self, address: str, **_kwargs):
        raise OSError(f"tests never open a VISA resource ({address})")

    def close(self) -> None:
        self.closed = True


def offline_runtime_services() -> RuntimeServices:
    """``RuntimeServices`` whose VISA runtime never reaches the VISA library."""
    return RuntimeServices(visa=VisaRuntime(manager_factory=OfflineVisaManager))
