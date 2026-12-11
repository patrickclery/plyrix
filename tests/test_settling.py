"""ARR-05: audio still being written is never left as a miss, by a run or a drain."""

import contextlib
import json
import os
import shutil
import time
from pathlib import Path

from conftest import (
    FIXTURES,
    RunCli,
    StubLrclib,
    copy_track,
    parse_counts,
    run_lib,
    state_db_path,
)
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


def partial_opus(lib: Path, album: str = "Album", name: str = "t.opus") -> tuple[Path, bytes]:
    """Write the first 60 percent of t.opus under lib, and return it with the whole file's bytes."""
    whole = (FIXTURES / "t.opus").read_bytes()
    directory = lib / album
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_bytes(whole[: len(whole) * 6 // 10])
    return path, whole


def intact_reference(
    tmp_path: Path, run_cli: RunCli, stub_lrclib: StubLrclib
) -> tuple[TrackResult | None, bytes | None]:
    """Run an intact t.opus in its own library and state folder, and return its row and lyrics."""
    base = tmp_path / "reference"
    lib = base / "lib"
    track = copy_track_as(lib, "t.opus")
    age(track)
    proc = run_cli(
        ["run", lib],
        env={
            "PLYRIX_LRCLIB_URL": stub_lrclib.base_url,
            "PLYRIX_WATCH_SETTLE": "600",
            "XDG_STATE_HOME": str(base / "state"),
        },
    )
    assert proc.returncode == 0, proc.stderr
    lrc = track.with_suffix(".lrc")
    return ledger_row(base, track), lrc.read_bytes() if lrc.exists() else None


def copy_track_as(lib: Path, name: str) -> Path:
    """Copy the fixture of this name to lib/Album/name, and return the copy."""
    directory = lib / "Album"
    directory.mkdir(parents=True, exist_ok=True)
    return Path(shutil.copyfile(FIXTURES / name, directory / name))


def test_a_truncated_file_still_being_written_is_not_a_miss(
    tmp_path: Path, run_cli: RunCli, stub_lrclib: StubLrclib
) -> None:
    lib = tmp_path / "lib"
    track, whole = partial_opus(lib)

    first = run_lib(run_cli, stub_lrclib, lib, PLYRIX_WATCH_SETTLE="600")

    assert first.returncode == 0, first.stderr
    counts = parse_counts(first.stdout)
    assert counts["settling"] == 1
    assert (counts["no_match"], counts["untagged"], counts["unreadable"]) == (0, 0, 0)
    assert not track.with_suffix(".lrc").exists()
    assert ledger_row(tmp_path, track) is None

    track.write_bytes(whole)
    age(track)
    second = run_lib(run_cli, stub_lrclib, lib, PLYRIX_WATCH_SETTLE="600")

    assert second.returncode == 0, second.stderr
    assert parse_counts(second.stdout)["settling"] == 0
    row, lyrics = intact_reference(tmp_path, run_cli, stub_lrclib)
    done = ledger_row(tmp_path, track)
    assert done is not None and row is not None
    assert (done.outcome, done.reason) == (row.outcome, row.reason)
    lrc = track.with_suffix(".lrc")
    assert (lrc.read_bytes() if lrc.exists() else None) == lyrics


def test_a_stalled_writers_partial_row_is_replaced_once_the_file_changes(
    tmp_path: Path, run_cli: RunCli, stub_lrclib: StubLrclib
) -> None:
    """A writer that stalls longer than watch_settle can leave a row for the partial file.

    CONTEXT [Partial files]: that row is keyed on the file's size and mtime, so the track is read
    again once the file changes, and ends as an intact copy of the same file does.
    """
    lib = tmp_path / "lib"
    track, whole = partial_opus(lib)
    age(track)

    first = run_lib(run_cli, stub_lrclib, lib, PLYRIX_WATCH_SETTLE="600")

    assert first.returncode == 0, first.stderr
    assert parse_counts(first.stdout)["settling"] == 0
    partial = ledger_row(tmp_path, track)
    assert partial is not None and partial.size == track.stat().st_size
    assert partial.size < len(whole)

    track.write_bytes(whole)
    age(track, 2 * HOUR)
    second = run_lib(run_cli, stub_lrclib, lib, PLYRIX_WATCH_SETTLE="600")

    assert second.returncode == 0, second.stderr
    healed = ledger_row(tmp_path, track)
    assert healed is not None and healed.size == len(whole)
    row, lyrics = intact_reference(tmp_path, run_cli, stub_lrclib)
    assert row is not None
    assert (healed.outcome, healed.reason) == (row.outcome, row.reason)
    lrc = track.with_suffix(".lrc")
    assert (lrc.read_bytes() if lrc.exists() else None) == lyrics


def test_verbose_names_a_settling_file(
    tmp_path: Path, run_cli: RunCli, stub_lrclib: StubLrclib
) -> None:
    lib = tmp_path / "lib"
    copy_track(lib, name="young.flac")

    proc = run_cli(
        ["run", lib, "--verbose"],
        env={"PLYRIX_LRCLIB_URL": stub_lrclib.base_url, "PLYRIX_WATCH_SETTLE": "600"},
    )

    assert proc.returncode == 0, proc.stderr
    assert b"settling Album/young.flac" in proc.stdout.splitlines()


def test_the_report_counts_settling(
    tmp_path: Path, run_cli: RunCli, stub_lrclib: StubLrclib
) -> None:
    lib = tmp_path / "lib"
    copy_track(lib, name="young.flac")
    report = tmp_path / "report.json"

    proc = run_cli(
        ["run", lib, "--report", report],
        env={"PLYRIX_LRCLIB_URL": stub_lrclib.base_url, "PLYRIX_WATCH_SETTLE": "600"},
    )

    assert proc.returncode == 0, proc.stderr
    assert json.loads(report.read_text())["counts"]["settling"] == 1


def test_a_window_of_zero_reads_a_fresh_file(
    tmp_path: Path, run_cli: RunCli, stub_lrclib: StubLrclib
) -> None:
    lib = tmp_path / "lib"
    track = copy_track(lib)

    proc = run_lib(run_cli, stub_lrclib, lib, PLYRIX_WATCH_SETTLE="0")

    assert proc.returncode == 0, proc.stderr
    assert parse_counts(proc.stdout)["settling"] == 0
    assert track.with_suffix(".lrc").exists()
