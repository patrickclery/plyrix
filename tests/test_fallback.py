"""TRU-05: a remaster-title match is a fallback, and the ledger, the counts and explain say so."""

import sqlite3
from pathlib import Path

from conftest import (
    RECORD,
    RunCli,
    StubLrclib,
    copy_track,
    nonzero,
    run_lib,
    state_db_path,
)

REMASTER = {**RECORD, "trackName": "Fixture Title (Remastered 2011)"}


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
