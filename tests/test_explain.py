"""TRU-02: plyrix explain shows why one track did or did not get lyrics, and changes nothing.

Every command runs in a child through run_cli, as the command installs the write tripwire, which
is process-wide and can't be undone in the pytest process.
"""

import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import RunCli, StubLrclib, cli_env, copy_track, snap, state_db_path
from plyrix.domain import MATCHER_VERSION
from plyrix.state import db
from test_drain import hold_the_ledger

NOT_FOUND: tuple[int, object] = (404, {"name": "TrackNotFound"})
# A child that waits 30 s for a held ledger, if anything makes it wait at all.
EXPLAIN_WITH_A_LONG_LOCK_WAIT = """
import sys

from plyrix import cli
from plyrix.state import db

db.LOCK_WAIT_S = 30
cli.app(sys.argv[1:])
"""


def explain_env(lib: Path, stub: StubLrclib) -> dict[str, str]:
    return {"PLYRIX_MUSIC_ROOT": str(lib), "PLYRIX_LRCLIB_URL": stub.base_url}


def test_explain_prints_the_tags_and_the_lookup_a_run_makes(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = copy_track(lib)

    proc = run_cli(["explain", track], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.decode().splitlines()
    assert "tag artist Fixture Artist" in lines
    assert "tag title Fixture Title" in lines
    assert "tag album Fixture Album" in lines
    assert any(line.startswith("search artist ") for line in lines)
    assert any(line.startswith("step 1 get found ") for line in lines)
    assert "verdict synced 7" in lines


def test_explain_asks_lrclib_what_a_run_asks(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = copy_track(lib)
    stub_lrclib.status, stub_lrclib.body = NOT_FOUND

    ran = run_cli(["run", lib, "--dry-run"], env={"PLYRIX_LRCLIB_URL": stub_lrclib.base_url})
    assert ran.returncode == 0, ran.stderr
    asked_by_a_run = list(stub_lrclib.requests)
    assert len(asked_by_a_run) > 1
    stub_lrclib.requests.clear()

    proc = run_cli(["explain", track], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 0, proc.stderr
    assert stub_lrclib.requests == asked_by_a_run
    assert b"verdict no_match not_found -" in proc.stdout


def run_first(run_cli: RunCli, stub: StubLrclib, lib: Path) -> None:
    ran = run_cli(["run", lib], env={"PLYRIX_LRCLIB_URL": stub.base_url})
    assert ran.returncode == 0, ran.stderr


def test_explain_shows_the_ledger_row_and_each_sidecar_owner(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = copy_track(lib)
    run_first(run_cli, stub_lrclib, lib)

    proc = run_cli(["explain", track], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.decode().splitlines()
    [ledger] = [line for line in lines if line.startswith("ledger ")]
    assert "outcome synced" in ledger
    assert "lrclib_id 7" in ledger
    assert f"matcher_version {MATCHER_VERSION}" in ledger
    assert "checked_at 20" in ledger
    assert "dump_id " in ledger
    assert "sidecar t.lrc plyrix's origin written" in lines
    assert "sidecar t.txt absent" in lines


def test_explain_tells_an_edited_file_and_a_foreign_file_apart(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = copy_track(lib)
    run_first(run_cli, stub_lrclib, lib)
    lrc = track.with_suffix(".lrc")
    lrc.write_bytes(lrc.read_bytes() + b"[00:03.00] a person added this\n")
    track.with_suffix(".txt").write_bytes(b"notes a person wrote\n")

    proc = run_cli(["explain", track], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.decode().splitlines()
    assert "sidecar t.lrc edited origin written" in lines
    assert "sidecar t.txt not plyrix's" in lines


def test_explain_on_a_track_with_no_row_says_so(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = copy_track(lib)

    proc = run_cli(["explain", track], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 0, proc.stderr
    assert "ledger none" in proc.stdout.decode().splitlines()


def tree(*roots: Path) -> dict[Path, tuple[str, int, int, int, int, int, int]]:
    return {path: snap(path) for root in roots if root.exists() for path in sorted(root.rglob("*"))}


def test_explain_writes_nothing(tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli) -> None:
    lib = tmp_path / "lib"
    track = copy_track(lib)
    run_first(run_cli, stub_lrclib, lib)
    before = tree(lib, tmp_path / "state", tmp_path / "config")
    ledger = snap(state_db_path(tmp_path))

    proc = run_cli(["explain", track], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 0, proc.stderr
    assert snap(state_db_path(tmp_path)) == ledger
    assert tree(lib, tmp_path / "state", tmp_path / "config") == before


def test_explain_reads_a_held_ledger_without_waiting(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = copy_track(lib)
    run_first(run_cli, stub_lrclib, lib)
    holder = hold_the_ledger(tmp_path)
    try:
        held = snap(state_db_path(tmp_path))
        started = time.monotonic()
        proc = subprocess.run(
            [sys.executable, "-c", EXPLAIN_WITH_A_LONG_LOCK_WAIT, "explain", track],
            env=cli_env(tmp_path, explain_env(lib, stub_lrclib)),
            capture_output=True,
            check=False,
            timeout=60,
        )
        elapsed = time.monotonic() - started
        assert snap(state_db_path(tmp_path)) == held
    finally:
        holder.close()

    assert proc.returncode == 0, proc.stderr
    assert elapsed < 10
    lines = proc.stdout.decode().splitlines()
    assert any(line.startswith("ledger outcome synced ") for line in lines)
    assert "sidecar t.lrc plyrix's origin written" in lines


def one_run_ledger(tmp_path: Path) -> Path:
    path = tmp_path / "ledger.db"
    conn = db.connect(path)
    db.begin_run(conn, "test")
    conn.close()
    return path


def test_a_lock_free_read_of_a_changing_ledger_stops_with_75(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = one_run_ledger(tmp_path)
    ledger = snap(path)
    calls: list[int] = []

    def changing(_path: Path) -> tuple[int, int, int]:
        calls.append(1)
        return 1, 1, len(calls)

    monkeypatch.setattr(db, "_file_state", changing)

    with pytest.raises(db.StateError) as raised:
        db._copy_unlocked(path, sqlite3.connect(":memory:"))

    assert raised.value.exit_code == 75
    assert len(calls) == 4
    assert snap(path) == ledger


def test_a_lock_free_read_of_a_still_ledger_keeps_the_copy(tmp_path: Path) -> None:
    path = one_run_ledger(tmp_path)
    ledger = snap(path)
    memory = sqlite3.connect(":memory:")

    db._copy_unlocked(path, memory)

    assert memory.execute("SELECT count(*) FROM runs").fetchone()[0] == 1
    assert snap(path) == ledger
