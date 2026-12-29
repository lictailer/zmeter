"""Channel specs (ADR 006, section 2): what a channel is."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from .ids import ChannelId


class ChannelKind(str, Enum):
    SCALAR = "scalar"
    ARRAY = "array"


class Access(str, Enum):
    READ = "r"
    WRITE = "w"
    READ_WRITE = "rw"

    @property
    def readable(self) -> bool:
        return self in (Access.READ, Access.READ_WRITE)

    @property
    def writable(self) -> bool:
        return self in (Access.WRITE, Access.READ_WRITE)


class Origin(str, Enum):
    """``physical``: a declarative device through its Runner; ``virtual``:
    computed from other channels or built in; ``legacy``: an old-style device
    through its reflected callables (unit and limits unknown)."""

    PHYSICAL = "physical"
    VIRTUAL = "virtual"
    LEGACY = "legacy"


def _check_limits(limits):
    if limits is None:
        return None
    try:
        low, high = limits
    except (TypeError, ValueError):
        raise ValueError(f"limits must be (low, high) or None, got {limits!r}") from None
    low = None if low is None else float(low)
    high = None if high is None else float(high)
    if low is not None and high is not None and low > high:
        raise ValueError(f"limits low {low} is above high {high}")
    return (low, high)


@dataclass(frozen=True)
class ChannelSpec:
    """What a channel is.

    ``limits`` is the device limit (maximum range) as ``(low, high)``, a side
    ``None`` meaning no bound on that side; ``None`` as a whole means "not
    declared". ``shape`` is the array shape when known. ``max_step`` and
    ``max_rate`` (units per second) are reserved for a device that needs a cap
    on how far or how fast one write may move it; no device sets them yet and
    nothing reads them.
    """

    id: ChannelId
    kind: ChannelKind = ChannelKind.SCALAR
    access: Access = Access.READ_WRITE
    unit: str | None = None
    limits: tuple[float | None, float | None] | None = None
    shape: tuple[int, ...] | None = None
    origin: Origin = Origin.LEGACY
    max_step: float | None = None
    max_rate: float | None = None

    def __post_init__(self):
        if not isinstance(self.id, ChannelId):
            raise TypeError(f"ChannelSpec id must be a ChannelId, got {self.id!r}")
        object.__setattr__(self, "kind", ChannelKind(self.kind))
        object.__setattr__(self, "access", Access(self.access))
        object.__setattr__(self, "origin", Origin(self.origin))
        object.__setattr__(self, "limits", _check_limits(self.limits))
        if self.shape is not None:
            object.__setattr__(self, "shape", tuple(int(size) for size in self.shape))
