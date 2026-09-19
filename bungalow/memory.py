"""The memory the app is allowed (M8.8): the container's cgroup limit, read
on each call because ``docker update`` changes it under a live container.
cgroup v2 (``memory.max``) first, v1 second. Without a readable limit of
its own — "max", a v1 "no limit" value, no file, a transient read error —
the answer is CONSERVATIVE: the smaller of a quarter of the host's
``MemTotal`` and an assumed 2 GiB. Inside a container ``/proc/meminfo`` is
the HOST's memory, and a container under ``--cgroupns=host`` or a limited
parent slice reads no limit of its own, so a fallback that scaled with the
host would raise the ceilings exactly when they should stay put. The
ceilings in ``bungalow.limits`` derive from this number."""

from pathlib import Path
from typing import Literal

CGROUP_V2 = Path("/sys/fs/cgroup/memory.max")
CGROUP_V1 = Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")
MEMINFO = Path("/proc/meminfo")

# cgroup v1 reports "no limit" as a number near 2^63; anything this large is
# no limit for our purposes.
UNLIMITED_FLOOR = 1 << 60
HOST_FRACTION = 4
ASSUMED_BYTES = 2 * 1024 * 1024 * 1024

Source = Literal["cgroup", "host", "unknown"]


def _read_int(path: Path) -> int | None:
    try:
        text = path.read_text().strip()
    except OSError:
        return None
    try:
        value = int(text)
    except ValueError:
        return None  # v2's "max" (no limit) lands here, like any non-number
    return None if value >= UNLIMITED_FLOOR or value <= 0 else value


def _host_total() -> int | None:
    try:
        for line in MEMINFO.read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def limit_bytes() -> tuple[int, Source]:
    """``(bytes, source)``: the cgroup limit; else a quarter of the host, at
    most the assumed 2 GiB (``"host"``); else the assumed 2 GiB."""
    for path in (CGROUP_V2, CGROUP_V1):
        value = _read_int(path)
        if value is not None:
            return value, "cgroup"
    host = _host_total()
    if host is not None:
        return min(host // HOST_FRACTION, ASSUMED_BYTES), "host"
    return ASSUMED_BYTES, "unknown"
