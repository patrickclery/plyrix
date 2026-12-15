"""TRU-03: plyrix reject undoes a wrong match, and no later run chooses that LRCLIB row again.

Every command runs in a child, through run_cli or run_patched, as a command installs the write
tripwire, which is process-wide and can't be undone in the pytest process.
"""

import hashlib
import os
import sqlite3
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from conftest import (
    CANARY,
    RECORD,
    RunCli,
    StubLrclib,
    StubPlex,
    cli_env,
    copy_track,
    ledger_rows,
    non_notice_lines,
    nonzero,
    plex_track,
    run_lib,
    snap,
    state_db_path,
)
from plyrix.domain import ORIGIN_PROVED, ORIGIN_WRITTEN, Kind, show
from plyrix.state import db
from test_drain import hold_the_ledger
from test_explain import SIBLING, explain_env
from test_plex_refresh import plex_env, published_one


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


# reject's edges: no id, edited or adopted files, a dry run, the lock, and a second reject

# One named patch applied in the child before the command runs, so a patched function is only ever
# patched, and the write tripwire only ever installed, in a child.
PATCHED_COMMAND = """
import os
import sys

from plyrix import cli, explain, removal, sidecars

patch, *args = sys.argv[1:]
if patch == "fail_unlink":
    sidecars.remove_checked = lambda *_: sidecars.Removal.FAILED
elif patch == "plant_write":

    def plant(conn, root, audio, dry_run):
        with open(os.path.join(os.path.dirname(audio), b"planted.jpg"), "wb") as handle:
            handle.write(b"x")

    removal.reject = plant
elif patch == "plant_explain_write":

    def account(settings, path):
        with open(os.path.join(os.path.dirname(path), b"planted.jpg"), "wb") as handle:
            handle.write(b"x")

    explain.account = account
else:
    sys.exit(2)
cli.app(args)
"""
TABLES = ("sidecars", "tracks", "rejections", "refresh_removed")


def run_patched(
    tmp_path: Path, patch: str, args: Sequence[str | bytes | Path], env: dict[str, str]
) -> "subprocess.CompletedProcess[bytes]":
    """Run a command in a child that applies one named patch first, and return the result."""
    return subprocess.run(
        [sys.executable, "-c", PATCHED_COMMAND, patch, *args],
        env=cli_env(tmp_path, env),
        capture_output=True,
        check=False,
        timeout=120,
    )


def dump(tmp_path: Path) -> dict[str, list[tuple[object, ...]]]:
    """Return every row of the tables reject touches, for a before and after."""
    return {table: ledger(tmp_path, f"SELECT * FROM {table} ORDER BY 1") for table in TABLES}


def test_reject_with_no_id_changes_nothing_and_exits_1(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = copy_track(lib)
    before = snap(track)

    never_run = run_cli(["reject", track], env=explain_env(lib, stub_lrclib))

    assert never_run.returncode == 1
    assert non_notice_lines(never_run.stderr) == [
        b"plyrix: this track has no LRCLIB match to reject"
    ]
    assert never_run.stdout == b""
    assert not state_db_path(tmp_path).exists()
    assert snap(track) == before

    adopted = lib / "Album" / "t.txt"
    adopted.write_bytes(b"words a person wrote\n")
    adopt(tmp_path, adopted, None)
    held = dump(tmp_path)

    no_id = run_cli(["reject", track], env=explain_env(lib, stub_lrclib))

    assert no_id.returncode == 1
    assert non_notice_lines(no_id.stderr) == [b"plyrix: this track has no LRCLIB match to reject"]
    assert dump(tmp_path) == held
    assert adopted.read_bytes() == b"words a person wrote\n"


def adopt(
    tmp_path: Path, sidecar: Path, lrclib_id: int | None, origin: str = ORIGIN_PROVED
) -> None:
    """Record a file as one plyrix adopted (or, given an origin, wrote), in a ledger of its own."""
    conn = db.connect(state_db_path(tmp_path))
    try:
        run_id = db.begin_run(conn, "test")
        data = sidecar.read_bytes()
        db.adopt(
            conn,
            os.fsencode(sidecar.resolve()),
            Kind.TXT,
            hashlib.sha256(data).hexdigest(),
            len(data),
            None,
            origin,
            lrclib_id,
            "",
            run_id,
        )
    finally:
        conn.close()


def test_reject_takes_the_id_from_the_sidecar_row(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = lrc_written_by_a_run(tmp_path, stub_lrclib, run_cli)
    with sqlite3.connect(state_db_path(tmp_path)) as conn:
        conn.execute("UPDATE tracks SET lrclib_id = NULL")

    proc = run_cli(["reject", track], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.decode().splitlines() == ["rejected 7", "removed Album/t.lrc"]
    assert not (lib / "Album" / "t.lrc").exists()
    assert ledger(tmp_path, "SELECT lrclib_id FROM rejections") == [(7,)]


def test_reject_leaves_an_edited_file_and_says_so(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = lrc_written_by_a_run(tmp_path, stub_lrclib, run_cli)
    lrc_file = lib / "Album" / "t.lrc"
    lrc_file.write_bytes(lrc_file.read_bytes() + b"[00:09.00] added by a person\n")
    edited = lrc_file.read_bytes()

    proc = run_cli(["reject", track], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.decode().splitlines() == ["rejected 7", "left_edited Album/t.lrc"]
    assert lrc_file.read_bytes() == edited
    # A changed file is no longer plyrix's, as the README says and as rename cleanup does (WR-03).
    assert ledger_rows(tmp_path) == []
    assert ledger(tmp_path, "SELECT lrclib_id FROM rejections") == [(7,)]
    assert ledger(tmp_path, "SELECT count(*) FROM tracks") == [(0,)]


def test_reject_on_an_adopted_file_with_an_id_records_and_removes_nothing(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = copy_track(lib)
    adopted = lib / "Album" / "t.txt"
    adopted.write_bytes(b"words a person wrote\n")
    adopt(tmp_path, adopted, 7)

    proc = run_cli(["reject", track], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.decode().splitlines() == ["rejected 7", "left_not_written Album/t.txt"]
    assert adopted.read_bytes() == b"words a person wrote\n"
    assert len(ledger_rows(tmp_path)) == 1
    assert ledger(tmp_path, "SELECT lrclib_id FROM rejections") == [(7,)]


def test_reject_dry_run_changes_nothing(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = lrc_written_by_a_run(tmp_path, stub_lrclib, run_cli)
    lrc_file = lib / "Album" / "t.lrc"
    files = snap(lrc_file)
    held = dump(tmp_path)

    proc = run_cli(["reject", track, "--dry-run"], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.decode().splitlines() == [
        "rejected 7",
        "removed Album/t.lrc",
        "dry run: nothing changed",
    ]
    assert snap(lrc_file) == files
    assert dump(tmp_path) == held


def test_reject_waits_its_turn(tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli) -> None:
    lib = tmp_path / "lib"
    track = lrc_written_by_a_run(tmp_path, stub_lrclib, run_cli)
    held = dump(tmp_path)
    holder = hold_the_ledger(tmp_path)
    try:
        proc = run_cli(["reject", track], env=explain_env(lib, stub_lrclib))
    finally:
        holder.close()

    assert proc.returncode == 75
    assert b"another plyrix run is using the state database" in proc.stderr
    assert (lib / "Album" / "t.lrc").exists()
    assert dump(tmp_path) == held


def test_dry_runs_take_no_lock(tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli) -> None:
    lib = tmp_path / "lib"
    track = lrc_written_by_a_run(tmp_path, stub_lrclib, run_cli)
    held = dump(tmp_path)
    env = explain_env(lib, stub_lrclib)
    holder = hold_the_ledger(tmp_path)
    try:
        rejected = run_cli(["reject", track, "--dry-run"], env=env)
        removed = run_cli(["remove", lib / "Album", "--dry-run"], env=env)
    finally:
        holder.close()

    assert rejected.returncode == 0, rejected.stderr
    assert rejected.stdout.decode().splitlines()[0] == "rejected 7"
    assert removed.returncode == 0, removed.stderr
    assert removed.stdout.decode().splitlines()[0] == "removed=1"
    assert (lib / "Album" / "t.lrc").exists()
    assert dump(tmp_path) == held


def test_dry_runs_leave_an_older_ledger_unmigrated(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = copy_track(lib)
    ledger_file = state_db_path(tmp_path)
    ledger_file.parent.mkdir(parents=True, exist_ok=True)
    older = len(db.SCHEMA) - 1
    with sqlite3.connect(ledger_file) as conn:
        for index in range(older):
            conn.executescript(f"BEGIN;{db.SCHEMA[index]};PRAGMA user_version={index + 1};COMMIT;")
    before = snap(ledger_file)
    env = explain_env(lib, stub_lrclib)

    rejected = run_cli(["reject", track, "--dry-run"], env=env)
    removed = run_cli(["remove", lib, "--dry-run"], env=env)

    assert rejected.returncode == 1, rejected.stderr
    assert removed.returncode == 0, removed.stderr
    assert snap(ledger_file) == before
    assert ledger(tmp_path, "PRAGMA user_version") == [(older,)]


def test_reject_outside_music_root_exits_2(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    outside = copy_track(tmp_path / "elsewhere")

    proc = run_cli(["reject", outside], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 2
    assert b"must be inside music_root" in proc.stderr


def test_reject_a_sidecar_path_rejects_its_track(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    lrc_written_by_a_run(tmp_path, stub_lrclib, run_cli)

    proc = run_cli(["reject", lib / "Album" / "t.lrc"], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.decode().splitlines() == ["rejected 7", "removed Album/t.lrc"]
    assert not (lib / "Album" / "t.lrc").exists()


def test_reject_twice_exits_1_the_second_time(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = lrc_written_by_a_run(tmp_path, stub_lrclib, run_cli)
    first = run_cli(["reject", track], env=explain_env(lib, stub_lrclib))
    assert first.returncode == 0, first.stderr
    held = dump(tmp_path)

    second = run_cli(["reject", track], env=explain_env(lib, stub_lrclib))

    assert second.returncode == 1
    assert non_notice_lines(second.stderr) == [b"plyrix: this track has no LRCLIB match to reject"]
    assert ledger(tmp_path, "SELECT count(*) FROM rejections") == [(1,)]
    assert dump(tmp_path) == held


def test_reject_after_a_no_match_exits_1_and_changes_nothing(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = lrc_written_by_a_run(tmp_path, stub_lrclib, run_cli)
    env = explain_env(lib, stub_lrclib)
    assert run_cli(["reject", track], env=env).returncode == 0
    second = run_lib(run_cli, stub_lrclib, lib)
    assert nonzero(second.stdout)["no_match_user_rejected"] == 1
    # The no_match row keeps the id of its closest miss, which the track never received.
    assert ledger(tmp_path, "SELECT outcome, lrclib_id FROM tracks") == [("no_match", 7)]
    held = dump(tmp_path)

    proc = run_cli(["reject", track], env=env)

    assert proc.returncode == 1
    assert non_notice_lines(proc.stderr) == [b"plyrix: this track has no LRCLIB match to reject"]
    assert proc.stdout == b""
    assert dump(tmp_path) == held


def test_reject_after_a_plain_relookup_rejects_only_the_row_the_txt_came_from(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = copy_track(lib)
    stub_lrclib.body = {**RECORD, "id": 7, "syncedLyrics": None, "plainLyrics": "alpha text"}
    assert run_lib(run_cli, stub_lrclib, lib).returncode == 0
    with sqlite3.connect(state_db_path(tmp_path)) as conn:
        conn.execute("UPDATE tracks SET matcher_version = 0")
    stub_lrclib.body = {**RECORD, "id": 9, "syncedLyrics": None, "plainLyrics": "beta text"}
    assert run_lib(run_cli, stub_lrclib, lib).returncode == 0
    # plyrix's own .txt is kept, so the track row names a row the file never held.
    assert (lib / "Album" / "t.txt").read_text() == "alpha text\n"
    assert ledger(tmp_path, "SELECT outcome, lrclib_id FROM tracks") == [("plain", 9)]
    assert ledger(tmp_path, "SELECT lrclib_id FROM sidecars") == [(7,)]

    proc = run_cli(["reject", track], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.decode().splitlines() == ["rejected 7", "removed Album/t.txt"]
    assert ledger(tmp_path, "SELECT lrclib_id FROM rejections") == [(7,)]


def test_reject_a_failed_unlink_exits_3_and_keeps_the_row(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = lrc_written_by_a_run(tmp_path, stub_lrclib, run_cli)
    lrc_file = lib / "Album" / "t.lrc"
    written = lrc_file.read_bytes()

    proc = run_patched(tmp_path, "fail_unlink", ["reject", track], explain_env(lib, stub_lrclib))

    assert proc.returncode == 3, proc.stderr
    assert proc.stdout.decode().splitlines() == ["rejected 7", "failed Album/t.lrc"]
    assert lrc_file.read_bytes() == written
    assert len(ledger_rows(tmp_path)) == 1
    assert ledger(tmp_path, "SELECT count(*) FROM tracks") == [(1,)]
    assert ledger(tmp_path, "SELECT lrclib_id FROM rejections") == [(7,)]


def test_reject_writes_nothing_outside_sidecar_names(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = lrc_written_by_a_run(tmp_path, stub_lrclib, run_cli)

    proc = run_patched(tmp_path, "plant_write", ["reject", track], explain_env(lib, stub_lrclib))

    assert proc.returncode == 70, proc.stderr
    assert b"write tripwire" in proc.stderr
    assert not (lib / "Album" / "planted.jpg").exists()


def test_explain_stopped_by_the_tripwire_exits_70(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = lrc_written_by_a_run(tmp_path, stub_lrclib, run_cli)

    proc = run_patched(
        tmp_path, "plant_explain_write", ["explain", track], explain_env(lib, stub_lrclib)
    )

    assert proc.returncode == 70, proc.stderr
    assert b"write tripwire" in proc.stderr
    assert b"Traceback" not in proc.stderr
    assert not (lib / "Album" / "planted.jpg").exists()


# Plex hears about a reject, and explain weighs the rejected ids as a run does


def test_a_reject_queues_its_album_for_plex(
    tmp_path: Path, stub_lrclib: StubLrclib, stub_plex: StubPlex, run_cli: RunCli
) -> None:
    lib = published_one(tmp_path, run_cli, stub_lrclib, stub_plex)
    env = plex_env(lib, stub_lrclib, stub_plex)
    refreshed = run_cli(["plex-refresh"], env=env)
    assert refreshed.returncode == 0, refreshed.stderr
    assert stub_plex.put_keys() == ["101"]

    rejected = run_cli(["reject", lib / "Album" / "t.flac"], env=env)
    assert rejected.returncode == 0, rejected.stderr
    assert not (lib / "Album" / "t.lrc").exists()
    assert ledger(tmp_path, "SELECT count(*) FROM sidecars") == [(0,)]
    assert ledger(tmp_path, "SELECT count(*) FROM refresh_removed") == [(1,)]

    again = run_cli(["plex-refresh"], env=env)
    assert again.returncode == 0, again.stderr
    assert stub_plex.put_keys() == ["101", "101"]
    assert ledger(tmp_path, "SELECT count(*) FROM refresh_removed") == [(0,)]

    last = run_cli(["plex-refresh"], env=env)
    assert last.returncode == 0, last.stderr
    assert stub_plex.put_keys() == ["101", "101"]


def test_a_dry_run_reject_queues_nothing(
    tmp_path: Path, stub_lrclib: StubLrclib, stub_plex: StubPlex, run_cli: RunCli
) -> None:
    lib = published_one(tmp_path, run_cli, stub_lrclib, stub_plex)
    env = plex_env(lib, stub_lrclib, stub_plex)
    assert run_cli(["plex-refresh"], env=env).returncode == 0
    assert stub_plex.put_keys() == ["101"]

    dry = run_cli(["reject", lib / "Album" / "t.flac", "--dry-run"], env=env)
    assert dry.returncode == 0, dry.stderr
    assert ledger(tmp_path, "SELECT count(*) FROM refresh_removed") == [(0,)]

    after = run_cli(["plex-refresh"], env=env)
    assert after.returncode == 0, after.stderr
    assert stub_plex.put_keys() == ["101"]


def test_explain_shows_the_rejected_ids_and_asks_with_them(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    stub_lrclib.search_body = [SIBLING]
    track = lrc_written_by_a_run(tmp_path, stub_lrclib, run_cli)
    rejected = run_cli(["reject", track], env=explain_env(lib, stub_lrclib))
    assert rejected.returncode == 0, rejected.stderr

    proc = run_cli(["explain", track], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.decode().splitlines()
    assert "rejected 7" in lines
    candidates = [line for line in lines if line.startswith("candidate ")]
    assert [line.split()[1] for line in candidates] == ["7", "8"]
    assert candidates[0].endswith(" user_rejected")
    assert " accepted" in candidates[1]
    assert "verdict synced 8 fallback no" in lines
    assert lines.index("rejected 7") < lines.index("verdict synced 8 fallback no")


# TRU-04: plyrix remove takes plyrix's lyric files out from under a path


def lib_of_two_tracks(tmp_path: Path, stub: StubLrclib, run_cli: RunCli) -> tuple[Path, Path, Path]:
    """Run over one album of two tracks, and return the library and the two audio files."""
    lib = tmp_path / "lib"
    first = copy_track(lib, "Album", "t.flac")
    second = copy_track(lib, "Album", "u.flac")
    proc = run_lib(run_cli, stub, lib)
    assert proc.returncode == 0, proc.stderr
    assert first.with_suffix(".lrc").exists()
    assert second.with_suffix(".lrc").exists()
    return lib, first, second


def test_remove_takes_plyrixs_files_out_of_a_folder(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib, first, second = lib_of_two_tracks(tmp_path, stub_lrclib, run_cli)
    audio = {track: snap(track) for track in (first, second)}
    tracks = ledger(tmp_path, "SELECT path FROM tracks ORDER BY 1")
    assert len(tracks) == 2

    proc = run_cli(["remove", lib / "Album"], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.decode().splitlines() == [
        "removed=2",
        "left_edited=0",
        "left_not_written=0",
    ]
    assert not first.with_suffix(".lrc").exists()
    assert not second.with_suffix(".lrc").exists()
    assert ledger_rows(tmp_path) == []
    assert {track: snap(track) for track in audio} == audio
    assert ledger(tmp_path, "SELECT path FROM tracks ORDER BY 1") == tracks

    again = run_lib(run_cli, stub_lrclib, lib)

    assert again.returncode == 0, again.stderr
    assert first.with_suffix(".lrc").exists()
    assert second.with_suffix(".lrc").exists()
    assert len(ledger_rows(tmp_path)) == 2


def test_remove_help_points_at_excludes(run_cli: RunCli) -> None:
    proc = run_cli(["remove", "--help"])

    assert proc.returncode == 0, proc.stderr
    assert b"excludes" in proc.stdout


def test_remove_leaves_edited_adopted_and_foreign_files(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = lrc_written_by_a_run(tmp_path, stub_lrclib, run_cli)
    edited = track.with_suffix(".lrc")
    edited.write_bytes(edited.read_bytes() + b"[00:09.00] added by a person\n")
    adopted = lib / "Album" / "u.txt"
    adopted.write_bytes(b"words a person wrote\n")
    adopt(tmp_path, adopted, None)
    foreign = lib / "Album" / "w.lrc"
    foreign.write_bytes(b"[00:01.00] someone else's\n")
    files = {path: path.read_bytes() for path in (edited, adopted, foreign)}
    held = dump(tmp_path)

    proc = run_cli(["remove", lib / "Album"], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.decode().splitlines() == [
        "removed=0",
        "left_edited=1",
        "left_not_written=1",
        "left_edited Album/t.lrc",
        "left_not_written Album/u.txt",
    ]
    assert {path: path.read_bytes() for path in files} == files
    # The edited file's row is forgotten, as it is no longer plyrix's; nothing else changes.
    after = dump(tmp_path)
    assert [os.path.basename(row[3]) for row in ledger_rows(tmp_path)] == [b"u.txt"]
    assert {table: rows for table, rows in after.items() if table != "sidecars"} == {
        table: rows for table, rows in held.items() if table != "sidecars"
    }

    again = run_cli(["remove", lib / "Album"], env=explain_env(lib, stub_lrclib))

    assert again.returncode == 0, again.stderr
    assert again.stdout.decode().splitlines() == [
        "removed=0",
        "left_edited=0",
        "left_not_written=1",
        "left_not_written Album/u.txt",
    ]


def test_remove_one_track_or_one_lyric_file(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib, first, second = lib_of_two_tracks(tmp_path, stub_lrclib, run_cli)
    plain = lib / "Album" / "t.txt"
    plain.write_bytes(b"plain words plyrix wrote\n")
    adopt(tmp_path, plain, None, ORIGIN_WRITTEN)
    env = explain_env(lib, stub_lrclib)

    one_track = run_cli(["remove", first], env=env)

    assert one_track.returncode == 0, one_track.stderr
    assert one_track.stdout.decode().splitlines() == [
        "removed=2",
        "left_edited=0",
        "left_not_written=0",
    ]
    assert not first.with_suffix(".lrc").exists()
    assert not plain.exists()
    assert second.with_suffix(".lrc").exists()
    assert len(ledger_rows(tmp_path)) == 1

    one_file = run_cli(["remove", second.with_suffix(".lrc")], env=env)

    assert one_file.returncode == 0, one_file.stderr
    assert one_file.stdout.decode().splitlines()[0] == "removed=1"
    assert not second.with_suffix(".lrc").exists()
    assert ledger_rows(tmp_path) == []


def test_remove_leaves_everything_outside_path_alone(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    others = ["Album 2", "Album2", "Album0", "Album-x"]
    audio = [copy_track(lib, name) for name in ["Album", *others]]
    proc = run_lib(run_cli, stub_lrclib, lib)
    assert proc.returncode == 0, proc.stderr
    kept = [path.with_suffix(".lrc") for path in audio[1:]]
    before = {path: snap(path) for path in [*kept, *audio]}

    removed = run_cli(["remove", lib / "Album"], env=explain_env(lib, stub_lrclib))

    assert removed.returncode == 0, removed.stderr
    assert removed.stdout.decode().splitlines()[0] == "removed=1"
    assert not audio[0].with_suffix(".lrc").exists()
    assert {path: snap(path) for path in [*kept, *audio]} == before
    assert len(ledger_rows(tmp_path)) == len(others)


def plex_lib_of_two_tracks(
    tmp_path: Path, run_cli: RunCli, lrclib: StubLrclib, stub: StubPlex
) -> Path:
    """Run over two tracks of one album, and have Plex list both under album 101."""
    lib = tmp_path / "lib"
    tracks = [copy_track(lib, "Album", name) for name in ("t.flac", "u.flac")]
    assert run_lib(run_cli, lrclib, lib).returncode == 0
    stub.location = os.path.realpath(lib)
    stub.tracks = [
        plex_track(str(201 + number), "101", os.fsencode(os.path.realpath(track)))
        for number, track in enumerate(tracks)
    ]
    return lib


def test_remove_dry_run_changes_nothing(
    tmp_path: Path, stub_lrclib: StubLrclib, stub_plex: StubPlex, run_cli: RunCli
) -> None:
    lib = plex_lib_of_two_tracks(tmp_path, run_cli, stub_lrclib, stub_plex)
    env = plex_env(lib, stub_lrclib, stub_plex)
    assert run_cli(["plex-refresh"], env=env).returncode == 0
    assert stub_plex.put_keys() == ["101"]
    files = [snap(lib / "Album" / name) for name in ("t.lrc", "u.lrc")]
    held = dump(tmp_path)

    proc = run_cli(["remove", lib / "Album", "--dry-run"], env=env)

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.decode().splitlines() == [
        "removed=2",
        "left_edited=0",
        "left_not_written=0",
        "dry run: nothing changed",
    ]
    assert [snap(lib / "Album" / name) for name in ("t.lrc", "u.lrc")] == files
    assert dump(tmp_path) == held
    after = run_cli(["plex-refresh"], env=env)
    assert after.returncode == 0, after.stderr
    assert stub_plex.put_keys() == ["101"]


def test_remove_twice_exits_0_and_changes_nothing(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib, _, _ = lib_of_two_tracks(tmp_path, stub_lrclib, run_cli)
    env = explain_env(lib, stub_lrclib)
    assert run_cli(["remove", lib / "Album"], env=env).returncode == 0
    held = dump(tmp_path)

    second = run_cli(["remove", lib / "Album"], env=env)

    assert second.returncode == 0, second.stderr
    assert second.stdout.decode().splitlines() == [
        "removed=0",
        "left_edited=0",
        "left_not_written=0",
    ]
    assert dump(tmp_path) == held


def test_remove_with_no_ledger_exits_0_and_makes_none(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    copy_track(lib)

    proc = run_cli(["remove", lib], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.decode().splitlines() == ["removed=0", "left_edited=0", "left_not_written=0"]
    assert not state_db_path(tmp_path).exists()


def test_remove_waits_its_turn(tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli) -> None:
    lib, first, _ = lib_of_two_tracks(tmp_path, stub_lrclib, run_cli)
    held = dump(tmp_path)
    holder = hold_the_ledger(tmp_path)
    try:
        proc = run_cli(["remove", lib / "Album"], env=explain_env(lib, stub_lrclib))
    finally:
        holder.close()

    assert proc.returncode == 75
    assert b"another plyrix run is using the state database" in proc.stderr
    assert first.with_suffix(".lrc").exists()
    assert dump(tmp_path) == held


def test_remove_outside_music_root_exits_2(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    outside = copy_track(tmp_path / "elsewhere")

    proc = run_cli(["remove", outside.parent], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 2
    assert b"must be inside music_root" in proc.stderr
    assert proc.stdout == b""


def test_remove_queues_the_album_for_plex(
    tmp_path: Path, stub_lrclib: StubLrclib, stub_plex: StubPlex, run_cli: RunCli
) -> None:
    lib = published_one(tmp_path, run_cli, stub_lrclib, stub_plex)
    env = plex_env(lib, stub_lrclib, stub_plex)
    assert run_cli(["plex-refresh"], env=env).returncode == 0
    assert stub_plex.put_keys() == ["101"]

    removed = run_cli(["remove", lib / "Album"], env=env)
    assert removed.returncode == 0, removed.stderr
    assert not (lib / "Album" / "t.lrc").exists()
    assert ledger(tmp_path, "SELECT count(*) FROM refresh_removed") == [(1,)]

    again = run_cli(["plex-refresh"], env=env)
    assert again.returncode == 0, again.stderr
    assert stub_plex.put_keys() == ["101", "101"]
    assert ledger(tmp_path, "SELECT count(*) FROM refresh_removed") == [(0,)]

    last = run_cli(["plex-refresh"], env=env)
    assert last.returncode == 0, last.stderr
    assert stub_plex.put_keys() == ["101", "101"]


def test_remove_a_failed_unlink_exits_3_and_keeps_the_row(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    lrc_written_by_a_run(tmp_path, stub_lrclib, run_cli)
    lrc_file = lib / "Album" / "t.lrc"
    written = lrc_file.read_bytes()

    proc = run_patched(
        tmp_path, "fail_unlink", ["remove", lib / "Album"], explain_env(lib, stub_lrclib)
    )

    assert proc.returncode == 3, proc.stderr
    assert proc.stdout.decode().splitlines() == [
        "removed=0",
        "left_edited=0",
        "left_not_written=0",
        "failed=1",
        "failed Album/t.lrc",
    ]
    assert lrc_file.read_bytes() == written
    assert len(ledger_rows(tmp_path)) == 1
    assert ledger(tmp_path, "SELECT count(*) FROM refresh_removed") == [(0,)]


# One rule for every removal (WR-08): a gone file is never counted as removed, and its row goes only
# when its folder still lists audio, as an unmount looks the same as a removal.


def test_remove_forgets_a_gone_file_beside_its_audio_and_counts_nothing(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib, first, second = lib_of_two_tracks(tmp_path, stub_lrclib, run_cli)
    first.with_suffix(".lrc").unlink()
    env = explain_env(lib, stub_lrclib)

    dry = run_cli(["remove", lib / "Album", "--dry-run"], env=env)

    assert dry.returncode == 0, dry.stderr
    assert dry.stdout.decode().splitlines()[0] == "removed=1"

    proc = run_cli(["remove", lib / "Album"], env=env)

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.decode().splitlines() == [
        "removed=1",
        "left_edited=0",
        "left_not_written=0",
    ]
    assert not second.with_suffix(".lrc").exists()
    assert ledger_rows(tmp_path) == []
    assert ledger(tmp_path, "SELECT count(*) FROM refresh_removed") == [(1,)]


def test_remove_keeps_the_rows_of_a_folder_that_vanished(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    copy_track(lib, "Album", "t.flac")
    copy_track(lib, "Other", "u.flac")
    assert run_lib(run_cli, stub_lrclib, lib).returncode == 0
    rows = ledger_rows(tmp_path)
    away = tmp_path / "away"
    (lib / "Album").rename(away)
    env = explain_env(lib, stub_lrclib)

    for args in (["--dry-run"], []):
        proc = run_cli(["remove", lib, *args], env=env)

        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.decode().splitlines()[:5] == [
            "removed=1",
            "left_edited=0",
            "left_not_written=0",
            "missing=1",
            "missing Album/t.lrc",
        ]
    assert [os.path.basename(row[3]) for row in ledger_rows(tmp_path)] == [b"t.lrc"]
    assert ledger_rows(tmp_path) == [row for row in rows if row[3].endswith(b"t.lrc")]

    away.rename(lib / "Album")
    back = run_lib(run_cli, stub_lrclib, lib)

    assert back.returncode == 0, back.stderr
    again = run_cli(["remove", lib / "Album"], env=env)
    assert again.stdout.decode().splitlines()[0] == "removed=1"
    assert not (lib / "Album" / "t.lrc").exists()


def test_an_unmounted_music_root_removes_and_forgets_nothing(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib, first, _ = lib_of_two_tracks(tmp_path, stub_lrclib, run_cli)
    held = dump(tmp_path)
    # An unmount leaves the mount point an empty folder.
    away = tmp_path / "away"
    (lib / "Album").rename(away)
    env = explain_env(lib, stub_lrclib)

    for args in (
        ["remove", lib],
        ["remove", lib / "Album"],
        ["remove", lib, "--dry-run"],
        ["reject", first],
    ):
        proc = run_cli(args, env=env)

        assert proc.returncode == 75, (args, proc.stderr)
        assert b"music_root (PLYRIX_MUSIC_ROOT) is missing or empty" in proc.stderr
        assert proc.stdout == b""
        assert dump(tmp_path) == held

    away.rename(lib / "Album")
    assert first.with_suffix(".lrc").exists()
    back = run_cli(["remove", lib / "Album"], env=env)
    assert back.stdout.decode().splitlines()[0] == "removed=2"


def test_remove_a_path_that_does_not_exist_exits_1(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib, first, _ = lib_of_two_tracks(tmp_path, stub_lrclib, run_cli)
    (lib / "Other").mkdir()
    held = dump(tmp_path)
    (lib / "Album").rename(tmp_path / "away")

    proc = run_cli(["remove", lib / "Album"], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 1
    assert non_notice_lines(proc.stderr) == [b"plyrix: the path to remove does not exist"]
    assert proc.stdout == b""
    assert dump(tmp_path) == held


def test_a_dry_run_reject_does_not_count_a_gone_file(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = lrc_written_by_a_run(tmp_path, stub_lrclib, run_cli)
    (lib / "Album" / "t.lrc").unlink()
    env = explain_env(lib, stub_lrclib)

    dry = run_cli(["reject", track, "--dry-run"], env=env)
    proc = run_cli(["reject", track], env=env)

    assert dry.returncode == proc.returncode == 0, proc.stderr
    assert dry.stdout.decode().splitlines() == ["rejected 7", "dry run: nothing changed"]
    assert proc.stdout.decode().splitlines() == ["rejected 7"]
    assert ledger_rows(tmp_path) == []
    assert ledger(tmp_path, "SELECT count(*) FROM refresh_removed") == [(0,)]


def test_remove_a_non_utf8_folder(tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli) -> None:
    lib = tmp_path / "lib"
    album = os.fsdecode(b"Alb\xffum")
    gone = copy_track(lib, album, "t.flac")
    edited = copy_track(lib, album, "u.flac")
    assert run_lib(run_cli, stub_lrclib, lib).returncode == 0
    kept = edited.with_suffix(".lrc")
    kept.write_bytes(kept.read_bytes() + b"[00:09.00] added by a person\n")

    proc = run_cli(["remove", lib / album], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 0, proc.stderr
    assert not gone.with_suffix(".lrc").exists()
    assert kept.exists()
    assert proc.stdout.decode().splitlines() == [
        "removed=1",
        "left_edited=1",
        "left_not_written=0",
        f"left_edited {show(b'Alb\xffum/u.lrc')}",
    ]
    assert b"\xff" not in proc.stdout
