"""M8.8: ``bungalow.memory.limit_bytes`` against fixture files — cgroup v2
with a number, v2 "max" (no limit) falling back to a quarter of the host, v1
with a number, v1's near-2^63 "no limit", and no files at all — and
``limits.ceilings`` at the container sizes that matter, with the floors and
hard caps."""

from pathlib import Path

import pytest

from bungalow import limits, memory

GIB = 1024**3


def point(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **files: str | None) -> None:
    for name in ("CGROUP_V2", "CGROUP_V1", "MEMINFO"):
        path = tmp_path / name
        content = files.get(name)
        if content is not None:
            path.write_text(content)
        monkeypatch.setattr(memory, name, path)


def test_cgroup_v2_number_wins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    point(monkeypatch, tmp_path, CGROUP_V2="2147483648\n", CGROUP_V1="1073741824",
          MEMINFO="MemTotal:       125441412 kB\n")
    assert memory.limit_bytes() == (2 * GIB, "cgroup")


def test_v2_max_falls_back_to_a_quarter_of_the_host_capped_at_the_assumed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    point(monkeypatch, tmp_path, CGROUP_V2="max\n", MEMINFO="MemTotal:       4194304 kB\n")
    assert memory.limit_bytes() == (4 * GIB // 4, "host")
    # A big host never lifts the ceilings past the assumed 2 GiB: inside a
    # container /proc/meminfo is the host's, and a container under
    # --cgroupns=host or a limited parent slice reads no limit of its own.
    point(monkeypatch, tmp_path, CGROUP_V2="max\n", MEMINFO="MemTotal:       125441412 kB\n")
    assert memory.limit_bytes() == (memory.ASSUMED_BYTES, "host")


def test_v1_number_and_v1_unlimited(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    point(monkeypatch, tmp_path, CGROUP_V1="4294967296", MEMINFO="MemTotal:       8000000 kB\n")
    assert memory.limit_bytes() == (4 * GIB, "cgroup")
    point(monkeypatch, tmp_path, CGROUP_V1="9223372036854771712",
          MEMINFO="MemTotal:       8000000 kB\n")
    assert memory.limit_bytes() == (min(8000000 * 1024 // 4, memory.ASSUMED_BYTES), "host")


def test_nothing_readable_assumes_two_gib(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    point(monkeypatch, tmp_path)
    assert memory.limit_bytes() == (memory.ASSUMED_BYTES, "unknown")
    point(monkeypatch, tmp_path, CGROUP_V2="garbage", MEMINFO="nothing useful\n")
    assert memory.limit_bytes() == (memory.ASSUMED_BYTES, "unknown")
    point(monkeypatch, tmp_path, CGROUP_V2="max", MEMINFO="MemTotal:       abc kB\n")
    assert memory.limit_bytes() == (memory.ASSUMED_BYTES, "unknown")


def test_ceilings_follow_the_container_within_the_bounds() -> None:
    assert limits.ceilings(1 * GIB) == {"max_upload_mb": 64, "pdf_max_pages": 16}
    assert limits.ceilings(2 * GIB) == {"max_upload_mb": 128, "pdf_max_pages": 32}
    assert limits.ceilings(4 * GIB) == {"max_upload_mb": 256, "pdf_max_pages": 64}
    assert limits.ceilings(16 * GIB) == {"max_upload_mb": 500, "pdf_max_pages": 200}
    # Floors: a tiny container still admits a 1 MB upload and a 4-page PDF.
    assert limits.ceilings(64 * 1024 * 1024) == {"max_upload_mb": 4, "pdf_max_pages": 4}
    assert limits.ceilings(1) == {"max_upload_mb": 1, "pdf_max_pages": 4}
