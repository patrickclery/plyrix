"""TRU-02: plyrix explain shows why one track did or did not get lyrics, and changes nothing.

Every command runs in a child through run_cli, as the command installs the write tripwire, which
is process-wide and can't be undone in the pytest process.
"""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import (
    CANARY,
    FIXTURES,
    RECORD,
    RunCli,
    StubLrclib,
    cli_env,
    copy_track,
    non_notice_lines,
    settings_for,
    snap,
    state_db_path,
    tags_with,
)
from plyrix import explain, lrc, tags
from plyrix.domain import MATCHER_VERSION
from plyrix.state import db
from test_drain import closed_url, hold_the_ledger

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
    assert "verdict synced 7 fallback no" in lines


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


def test_explain_refuses_a_path_outside_music_root(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    elsewhere = copy_track(tmp_path / "elsewhere")

    proc = run_cli(["explain", elsewhere], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 2
    assert proc.stdout == b""
    [line] = non_notice_lines(proc.stderr)
    assert line.startswith(b"plyrix: ")
    assert b"music_root" in line


def test_explain_accepts_a_sidecar_path_and_explains_its_track(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = copy_track(lib)

    named = run_cli(["explain", track], env=explain_env(lib, stub_lrclib))
    for suffix in (".lrc", ".txt"):
        proc = run_cli(["explain", track.with_suffix(suffix)], env=explain_env(lib, stub_lrclib))

        assert proc.returncode == 0, proc.stderr
        assert proc.stdout == named.stdout
    tag_lines = [line for line in named.stdout.decode().splitlines() if line.startswith("tag ")]
    assert "tag title Fixture Title" in tag_lines


def test_explain_names_no_track_and_exits_1(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = copy_track(lib)
    cover = track.parent / "cover.jpg"
    cover.write_bytes(b"not audio")
    orphan = track.parent / "gone.lrc"
    orphan.write_bytes(b"[00:00.00] a person wrote this\n")

    for named in (track.parent, track.parent / "missing.flac", cover, orphan):
        proc = run_cli(["explain", named], env=explain_env(lib, stub_lrclib))

        assert proc.returncode == 1, (named, proc.stderr)
        assert proc.stdout == b""
        [line] = non_notice_lines(proc.stderr)
        assert line.startswith(b"plyrix: ")
    assert stub_lrclib.requests == []


def make_skipped(lib: Path, problem: str) -> tuple[Path, dict[str, str]]:
    track = copy_track(lib)
    env: dict[str, str] = {}
    if problem == "excluded":
        env["PLYRIX_EXCLUDES"] = json.dumps(["Album"])
    elif problem == "symlink":
        track = track.parent / "link.flac"
        track.symlink_to("t.flac")
    elif problem == "stem_collision":
        shutil.copyfile(FIXTURES / "t.mp3", track.with_suffix(".mp3"))
    elif problem == "unreadable":
        # A run reports a FIFO named like audio as unreadable, and opening it would block.
        track = track.parent / "fifo.flac"
        os.mkfifo(track)
    else:
        env["PLYRIX_WATCH_SETTLE"] = "3600"
    return track, env


@pytest.mark.parametrize(
    "problem", ["excluded", "symlink", "stem_collision", "settling", "unreadable"]
)
def test_explain_says_why_a_run_skips_a_track(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli, problem: str
) -> None:
    lib = tmp_path / "lib"
    track, env = make_skipped(lib, problem)

    proc = run_cli(["explain", track], env={**explain_env(lib, stub_lrclib), **env})

    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.decode().splitlines()
    assert any(line.startswith(f"skipped {problem}") for line in lines)
    assert not any(line.startswith(("step ", "verdict ")) for line in lines)
    assert "ledger none" in lines
    assert any(line.startswith("sidecar ") for line in lines)
    assert stub_lrclib.requests == []
    assert stub_lrclib.probes == []


def test_explain_reports_unreadable_and_untagged_tracks(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    broken = copy_track(lib, name="broken.flac")
    broken.write_bytes(b"this is not a flac file")
    untagged = copy_track(lib, name="untagged.flac")
    shutil.copyfile(FIXTURES / "notags.flac", untagged)

    unreadable = run_cli(["explain", broken], env=explain_env(lib, stub_lrclib))
    no_tags = run_cli(["explain", untagged], env=explain_env(lib, stub_lrclib))

    assert unreadable.returncode == 0, unreadable.stderr
    assert "tags unreadable" in unreadable.stdout.decode().splitlines()
    assert no_tags.returncode == 0, no_tags.stderr
    assert "not looked up: untagged" in no_tags.stdout.decode().splitlines()
    assert stub_lrclib.requests == []


@pytest.mark.parametrize("down", ["closed", "rebuilding"])
def test_explain_with_lrclib_down_still_prints_tags_ledger_and_sidecars(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli, down: str
) -> None:
    lib = tmp_path / "lib"
    track = copy_track(lib)
    env = explain_env(lib, stub_lrclib)
    if down == "closed":
        env["PLYRIX_LRCLIB_URL"] = closed_url()
    else:
        stub_lrclib.preflight_search = (500, {})

    proc = run_cli(["explain", track], env=env)

    assert proc.returncode == 75, proc.stderr
    lines = proc.stdout.decode().splitlines()
    assert "tag title Fixture Title" in lines
    assert "ledger none" in lines
    assert "sidecar t.lrc absent" in lines
    assert any(line.startswith("lookup could not run: ") for line in lines)
    assert not any(line.startswith("verdict ") for line in lines)


def test_explain_escapes_control_characters(
    tmp_path: Path, stub_lrclib: StubLrclib, monkeypatch: pytest.MonkeyPatch
) -> None:
    track = copy_track(tmp_path / "lib")
    settings = settings_for(tmp_path, stub_lrclib, monkeypatch)
    hostile = tags_with(title="Bad\x1b[31mTitle\n", artist="Fixture\rArtist")
    monkeypatch.setattr(tags, "read", lambda _path: hostile)

    explained = explain.account(settings, bytes(track))

    assert explained.lines
    assert all(
        "\x1b" not in line and "\n" not in line and "\r" not in line for line in explained.lines
    )
    assert "tag title Bad\\x1b[31mTitle\\n" in explained.lines


PLAIN_ONLY = {**RECORD, "syncedLyrics": None}
WRONG_ARTIST = {**RECORD, "id": 9, "artistName": "Another Artist"}
SIBLING = {
    **RECORD,
    "id": 8,
    "syncedLyrics": "[00:00.50] one\n[00:01.50] two\n\n[00:02.50] three\n",
}
BEYOND_END = "[00:01.00] one\n[59:00.00] two\n"


def candidate_lines(stdout: bytes) -> list[str]:
    return [line for line in stdout.decode().splitlines() if line.startswith("candidate ")]


def test_explain_lists_each_candidate_with_its_reason(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = copy_track(lib)
    stub_lrclib.status, stub_lrclib.body = NOT_FOUND
    stub_lrclib.search_body = [PLAIN_ONLY, WRONG_ARTIST]

    proc = run_cli(["explain", track], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 0, proc.stderr
    accepted, doubtful = candidate_lines(proc.stdout)
    assert accepted.startswith("candidate 7 artist Fixture Artist title Fixture Title ")
    assert "album Fixture Album duration 3.0 synced none plain 1 lines instrumental no" in accepted
    assert accepted.endswith(" accepted")
    assert doubtful.startswith("candidate 9 artist Another Artist ")
    assert "synced 4 lines plain 1 lines instrumental no doubtful_artist" in doubtful
    assert CANARY.encode() not in proc.stdout


def test_explain_shows_the_timing_check(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = copy_track(lib)
    stub_lrclib.status, stub_lrclib.body = NOT_FOUND
    stub_lrclib.search_body = [{**RECORD, "syncedLyrics": BEYOND_END}, SIBLING]
    assert lrc.validate(BEYOND_END, 3.0) is not None

    proc = run_cli(["explain", track], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 0, proc.stderr
    failed, passed = candidate_lines(proc.stdout)
    assert failed.startswith("candidate 7 ")
    assert failed.endswith(" accepted timing failed")
    assert passed.startswith("candidate 8 ")
    assert "synced 3 lines" in passed
    assert passed.endswith(" accepted timing ok")


def test_explain_prints_a_candidate_seen_twice_once(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = copy_track(lib)
    stub_lrclib.body = PLAIN_ONLY
    stub_lrclib.search_body = [PLAIN_ONLY]

    proc = run_cli(["explain", track], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 0, proc.stderr
    assert len(candidate_lines(proc.stdout)) == 1
    assert proc.stdout.decode().count("step ") >= 3


def test_explain_weighs_candidates_and_verdict_with_one_rejected_set(
    tmp_path: Path, stub_lrclib: StubLrclib, monkeypatch: pytest.MonkeyPatch
) -> None:
    track = copy_track(tmp_path / "lib")
    settings = settings_for(tmp_path, stub_lrclib, monkeypatch)
    stub_lrclib.search_body = [SIBLING]
    monkeypatch.setattr(explain, "_rejected_ids", lambda _conn, _path: frozenset({7}))

    explained = explain.account(settings, bytes(track))

    candidates = [line for line in explained.lines if line.startswith("candidate ")]
    assert [line.split()[1] for line in candidates] == ["7", "8"]
    assert candidates[0].endswith(" user_rejected")
    assert candidates[1].endswith(" accepted timing ok")
    assert "verdict synced 8 fallback no" in explained.lines


REMASTER = {**RECORD, "trackName": "Fixture Title (Remastered 2011)"}


def test_explain_says_a_remaster_match_is_a_fallback(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = copy_track(lib)
    stub_lrclib.body = REMASTER

    before = run_cli(["explain", track], env=explain_env(lib, stub_lrclib))
    run_first(run_cli, stub_lrclib, lib)
    after = run_cli(["explain", track], env=explain_env(lib, stub_lrclib))

    assert before.returncode == 0, before.stderr
    assert "verdict synced 7 fallback yes" in before.stdout.decode().splitlines()
    assert after.returncode == 0, after.stderr
    lines = after.stdout.decode().splitlines()
    assert "verdict synced 7 fallback yes" in lines
    assert any(
        line.startswith("ledger outcome synced ") and line.endswith(" title_fallback yes")
        for line in lines
    )


def test_explain_says_an_exact_match_is_not_a_fallback(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = copy_track(lib)
    run_first(run_cli, stub_lrclib, lib)

    proc = run_cli(["explain", track], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.decode().splitlines()
    assert "verdict synced 7 fallback no" in lines
    assert any(line.endswith(" title_fallback no") for line in lines)


def test_explain_shows_an_unrecorded_fallback_as_unknown(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    track = copy_track(lib)
    run_first(run_cli, stub_lrclib, lib)
    with sqlite3.connect(state_db_path(tmp_path)) as conn:
        conn.execute("UPDATE tracks SET title_fallback = NULL")

    proc = run_cli(["explain", track], env=explain_env(lib, stub_lrclib))

    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.decode().splitlines()
    assert any(
        line.startswith("ledger outcome synced ") and line.endswith(" title_fallback -")
        for line in lines
    )
