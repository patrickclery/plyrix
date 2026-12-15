"""TRU-05: a remaster-title match is a fallback, and the ledger, the counts and explain say so."""

import os
import shutil
import sqlite3
from pathlib import Path

from conftest import (
    FIXTURES,
    RECORD,
    RunCli,
    StubLrclib,
    copy_track,
    nonzero,
    run_lib,
    state_db_path,
)

REMASTER = {**RECORD, "trackName": "Fixture Title (Remastered 2011)"}
INSTRUMENTAL = {**REMASTER, "instrumental": True, "syncedLyrics": None, "plainLyrics": None}
BEYOND_END = "[00:01.00] one\n[59:00.00] two\n"


def stored_fallback(tmp_path: Path) -> list[tuple[object, ...]]:
    with sqlite3.connect(state_db_path(tmp_path)) as conn:
        return conn.execute("SELECT title_fallback FROM tracks").fetchall()


def test_a_remaster_title_match_is_recorded_as_a_fallback(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    copy_track(lib)
    stub_lrclib.body = REMASTER

    proc = run_lib(run_cli, stub_lrclib, lib)

    assert proc.returncode == 0, proc.stderr
    counts = nonzero(proc.stdout)
    assert counts["written_lrc"] == 1
    assert counts["matched_fallback"] == 1
    assert (lib / "Album" / "t.lrc").exists()
    assert stored_fallback(tmp_path) == [(1,)]


def test_an_exact_title_match_stores_no_fallback(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    copy_track(lib)

    proc = run_lib(run_cli, stub_lrclib, lib)

    assert proc.returncode == 0, proc.stderr
    counts = nonzero(proc.stdout)
    assert counts["written_lrc"] == 1
    assert "matched_fallback" not in counts
    assert stored_fallback(tmp_path) == [(0,)]


def test_a_restamp_keeps_the_fallback_record(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = copy_track(lib)
    stub_lrclib.body = REMASTER
    assert run_lib(run_cli, stub_lrclib, lib).returncode == 0
    assert stored_fallback(tmp_path) == [(1,)]
    later = track.stat().st_mtime_ns + 10**9
    os.utime(track, ns=(later, later))

    proc = run_lib(run_cli, stub_lrclib, lib)

    assert proc.returncode == 0, proc.stderr
    assert "matched_fallback" not in nonzero(proc.stdout)
    with sqlite3.connect(state_db_path(tmp_path)) as conn:
        assert conn.execute("SELECT mtime_ns, title_fallback FROM tracks").fetchall() == [
            (later, 1)
        ]


def test_a_miss_after_a_fallback_stores_0(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = copy_track(lib)
    stub_lrclib.body = INSTRUMENTAL
    first = run_lib(run_cli, stub_lrclib, lib)
    assert first.returncode == 0, first.stderr
    assert nonzero(first.stdout)["matched_fallback"] == 1
    assert stored_fallback(tmp_path) == [(1,)]
    shutil.copyfile(FIXTURES / "albumartist_only.flac", track)
    stub_lrclib.status, stub_lrclib.body = 404, {"name": "TrackNotFound"}

    second = run_lib(run_cli, stub_lrclib, lib)

    assert second.returncode == 0, second.stderr
    counts = nonzero(second.stdout)
    assert counts["no_match_not_found"] == 1
    assert "matched_fallback" not in counts
    assert stored_fallback(tmp_path) == [(0,)]


def test_an_untagged_track_after_a_fallback_stores_0(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = copy_track(lib)
    stub_lrclib.body = INSTRUMENTAL
    first = run_lib(run_cli, stub_lrclib, lib)
    assert first.returncode == 0, first.stderr
    assert stored_fallback(tmp_path) == [(1,)]
    shutil.copyfile(FIXTURES / "notags.flac", track)

    second = run_lib(run_cli, stub_lrclib, lib)

    assert second.returncode == 0, second.stderr
    assert nonzero(second.stdout)["untagged"] == 1
    with sqlite3.connect(state_db_path(tmp_path)) as conn:
        assert conn.execute("SELECT outcome, lrclib_id, title_fallback FROM tracks").fetchall() == [
            ("untagged", None, 0)
        ]


def test_a_row_whose_timing_failed_is_no_fallback_even_with_a_remaster_title(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    copy_track(lib)
    stub_lrclib.body = {**REMASTER, "syncedLyrics": BEYOND_END, "plainLyrics": None}

    proc = run_lib(run_cli, stub_lrclib, lib)

    assert proc.returncode == 0, proc.stderr
    counts = nonzero(proc.stdout)
    assert counts["no_match_timing_rejected"] == 1
    assert "matched_fallback" not in counts
    assert stored_fallback(tmp_path) == [(0,)]
