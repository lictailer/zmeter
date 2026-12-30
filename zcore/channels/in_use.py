"""Which channels the running work uses (experience update part 3, item 3.3).

While a scan or a queue item runs, only what it uses is locked. The windows
name the running work (``CatalogConsumer.running``) with the channels in its
settings; ``resolve`` adds what these channels reach:

* the outputs of an artificial channel, and the source, target and readbacks
  of a compensated channel;
* the channels a device moves or reads itself, such as autofocus
  (``find_catalog_references`` of its panel).

Qt-free. Names are full channel names.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace

from .shift_compensation.logic import SOURCE_GROUP, TARGET_GROUP


@dataclass(frozen=True)
class RunningWork:
    """``name`` is how a message calls it, for example ``the running scan
    'gate sweep'``."""

    name: str
    written: frozenset[str] = frozenset()
    read: frozenset[str] = frozenset()

    @property
    def channels(self) -> frozenset[str]:
        return self.written | self.read


def reached(channels: Iterable[str], depends_on: Callable[[str], Iterable[str]]) -> frozenset[str]:
    """``channels`` and everything a write or a read of them reaches."""
    found, waiting = set(), list(channels)
    while waiting:
        channel = waiting.pop()
        if channel in found:
            continue
        found.add(channel)
        needed = depends_on(channel)
        if channel.startswith(f"{TARGET_GROUP}_"):
            # It names the compensated channels of its sources for the order
            # of a point only (``CompensatedTarget.depends_on``).
            needed = [name for name in needed if not name.startswith(f"{SOURCE_GROUP}_")]
        waiting.extend(needed)
    return frozenset(found)


def resolve(
    work: RunningWork,
    *,
    depends_on: Callable[[str], Iterable[str]],
    device_of: Callable[[str], str | None],
    equipment: Mapping[str, object],
    setters: Iterable[str],
    getters: Iterable[str],
) -> RunningWork:
    """``work`` with everything its channels reach (see the module docstring)."""
    written, read = reached(work.written, depends_on), reached(work.read, depends_on)
    for device in {device_of(channel) for channel in written | read}:
        finder = getattr(equipment.get(device), "find_catalog_references", None)
        if not callable(finder):
            continue

        def uses(**removed) -> bool:
            names = {"removed_setters": (), "removed_getters": (), "removed_device_labels": ()}
            return bool(finder(**(names | removed)))

        written |= reached([name for name in setters if uses(removed_setters={name})], depends_on)
        read |= reached([name for name in getters if uses(removed_getters={name})], depends_on)
    return replace(work, written=written, read=read)
