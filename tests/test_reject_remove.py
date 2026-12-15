"""TRU-03: plyrix reject undoes a wrong match, and no later run chooses that LRCLIB row again.

Every command runs in a child, through run_cli or run_patched, as a command installs the write
tripwire, which is process-wide and can't be undone in the pytest process.
"""

import sqlite3
from pathlib import Path

from conftest import (
    CANARY,
    RunCli,
    StubLrclib,
    copy_track,
    ledger_rows,
    nonzero,
    run_lib,
    state_db_path,
)
from test_explain import SIBLING, explain_env


def ledger(tmp_path: Path, sql: str) -> list[tuple[object, ...]]:
    with sqlite3.connect(state_db_path(tmp_path)) as conn:
        return conn.execute(sql).fetchall()


def lrc_written_by_a_run(tmp_path: Path, stub: StubLrclib, run_cli: RunCli) -> Path:
    """Run once over a library of one track, and return the track."""
    lib = tmp_path / "lib"
    track = copy_track(lib)
    first = run_lib(run_cli, stub, lib)
    assert first.returncode == 0, first.stderr
    assert (lib / "Album" / "t.lrc").exists()
    return track


def test_reject_removes_the_wrong_lyrics_and_the_next_run_picks_another_row(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    stub_lrclib.search_body = [SIBLING]
    track = lrc_written_by_a_run(tmp_path, stub_lrclib, run_cli)
    assert CANARY in (lib / "Album" / "t.lrc").read_text()
    assert ledger(tmp_path, "SELECT lrclib_id FROM tracks") == [(7,)]

    proc = run_cli(["reject", track], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.decode().splitlines()
    assert lines == ["rejected 7", "removed Album/t.lrc"]
    assert not (lib / "Album" / "t.lrc").exists()
    assert ledger_rows(tmp_path) == []
    assert ledger(tmp_path, "SELECT count(*) FROM tracks") == [(0,)]
    assert ledger(tmp_path, "SELECT lrclib_id FROM rejections") == [(7,)]

    second = run_lib(run_cli, stub_lrclib, lib)

    assert second.returncode == 0, second.stderr
    written = (lib / "Album" / "t.lrc").read_text()
    assert CANARY not in written
    assert "three" in written
    assert ledger(tmp_path, "SELECT lrclib_id FROM tracks") == [(8,)]
    assert ledger(tmp_path, "SELECT lrclib_id FROM sidecars") == [(8,)]


def test_a_rejected_only_row_leaves_the_track_with_no_match_user_rejected(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = lrc_written_by_a_run(tmp_path, stub_lrclib, run_cli)

    rejected = run_cli(["reject", track], env=explain_env(lib, stub_lrclib))
    assert rejected.returncode == 0, rejected.stderr
    second = run_lib(run_cli, stub_lrclib, lib)

    assert second.returncode == 0, second.stderr
    assert not (lib / "Album" / "t.lrc").exists()
    assert nonzero(second.stdout)["no_match_user_rejected"] == 1
    assert nonzero(second.stdout)["no_match"] == 1
