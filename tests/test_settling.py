"""ARR-05: audio still being written is never left as a miss, by a run or a drain."""

import contextlib
import os
import time
from pathlib import Path

from conftest import RunCli, StubLrclib, copy_track, parse_counts, run_lib, state_db_path
from plyrix.domain import TrackResult
from plyrix.state import db

HOUR = 3600


def age(path: Path, seconds: float = HOUR) -> None:
    """Set a file's mtime to some time ago."""
    then = time.time() - seconds
    os.utime(path, (then, then))


def ledger_row(tmp_path: Path, audio: Path) -> TrackResult | None:
    """Return what the ledger holds about an audio file, which it keys on the real path."""
    with contextlib.closing(db.connect(state_db_path(tmp_path))) as conn:
        return db.track_result(conn, os.fsencode(os.path.realpath(audio)))


def test_a_full_run_leaves_a_file_still_being_written_for_later(
    tmp_path: Path, run_cli: RunCli, stub_lrclib: StubLrclib
) -> None:
    lib = tmp_path / "lib"
    young = copy_track(lib, name="young.flac")
    old = copy_track(lib, name="old.flac")
    age(old)

    first = run_lib(run_cli, stub_lrclib, lib, PLYRIX_WATCH_SETTLE="600")

    assert first.returncode == 0, first.stderr
    counts = parse_counts(first.stdout)
    assert counts["settling"] == 1
    assert counts["synced"] == 1
    assert old.with_suffix(".lrc").exists()
    assert not young.with_suffix(".lrc").exists()
    assert ledger_row(tmp_path, young) is None

    age(young)
    second = run_lib(run_cli, stub_lrclib, lib, PLYRIX_WATCH_SETTLE="600")

    assert second.returncode == 0, second.stderr
    assert parse_counts(second.stdout)["settling"] == 0
    assert young.with_suffix(".lrc").exists()
