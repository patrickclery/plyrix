"""TRU-01: a run or drain removes the lyric files plyrix wrote under a renamed track's old name."""

import errno
import hashlib
import json
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

import pytest

from conftest import (
    RunCli,
    StubLrclib,
    copy_track,
    ledger_rows,
    lidarr_env,
    nonzero,
    parse_counts,
    run_lib,
    settings_for,
    snap,
    state_db_path,
)
from plyrix import hook, pipeline, removal, sidecars, spool, walker
from plyrix.config import Settings
from plyrix.domain import ORIGIN_PROVED, ORIGIN_TIMED, ORIGIN_WRITTEN, Kind, show
from plyrix.state import db
from test_drain import env_for, queue


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def row_names(tmp_path: Path) -> list[bytes]:
    return sorted(os.path.basename(row[3]) for row in ledger_rows(tmp_path))


def test_a_renamed_track_loses_its_old_lyric_file(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    old = copy_track(lib, "Album", "01 Old.flac")
    keep = copy_track(lib, "Album", "02 Keep.flac")
    first = run_lib(run_cli, stub_lrclib, lib)
    assert first.returncode == 0, first.stderr
    assert row_names(tmp_path) == [b"01 Old.lrc", b"02 Keep.lrc"]
    audio = {sha(old), sha(keep)}

    new = old.rename(lib / "Album" / "01 New.flac")
    second = run_lib(run_cli, stub_lrclib, lib)

    assert second.returncode == 0, second.stderr
    assert not (lib / "Album" / "01 Old.lrc").exists()
    assert (lib / "Album" / "01 New.lrc").exists()
    assert (lib / "Album" / "02 Keep.lrc").exists()
    assert row_names(tmp_path) == [b"01 New.lrc", b"02 Keep.lrc"]
    assert nonzero(second.stdout)["removed_orphan"] == 1
    assert {sha(new), sha(keep)} == audio


FOREIGN = b"notes a person wrote\n"
NOT_FOUND: tuple[int, object] = (404, {"name": "TrackNotFound"})


def two_tracks(
    tmp_path: Path, stub: StubLrclib, run_cli: RunCli, **env: str
) -> tuple[Path, Path, Path]:
    """Run over an album of 01 Old and 02 Keep, and return the library and the two tracks."""
    lib = tmp_path / "lib"
    old = copy_track(lib, "Album", "01 Old.flac")
    keep = copy_track(lib, "Album", "02 Keep.flac")
    first = run_lib(run_cli, stub, lib, **env)
    assert first.returncode == 0, first.stderr
    return lib, old, keep


def rename(track: Path, name: str = "01 New.flac") -> Path:
    return track.rename(track.with_name(name))


def ledger_row(tmp_path: Path, name: bytes) -> tuple[bytes, str, int, int | None] | None:
    with sqlite3.connect(state_db_path(tmp_path)) as conn:
        rows = conn.execute("SELECT path, sha256, size, mtime_ns FROM sidecars").fetchall()
    found = [row for row in rows if os.path.basename(row[0]) == name]
    return found[0] if found else None


def open_ledger(tmp_path: Path) -> db.Connection:
    return db.connect(state_db_path(tmp_path))


def test_an_edited_old_name_file_is_left_and_forgotten(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib, old, _ = two_tracks(tmp_path, stub_lrclib, run_cli)
    lrc = lib / "Album" / "01 Old.lrc"
    lrc.write_bytes(b"[00:01.00] someone's own words\n")
    edited = snap(lrc)
    rename(old)

    second = run_lib(run_cli, stub_lrclib, lib)

    assert second.returncode == 0, second.stderr
    assert snap(lrc) == edited
    assert ledger_row(tmp_path, b"01 Old.lrc") is None
    assert parse_counts(second.stdout)["orphan_left_edited"] == 1
    assert parse_counts(second.stdout)["removed_orphan"] == 0

    third = run_lib(run_cli, stub_lrclib, lib)

    counts = parse_counts(third.stdout)
    assert counts["orphan_left_edited"] == 0
    assert counts["removed_orphan"] == 0
    assert snap(lrc) == edited


def test_a_file_plyrix_never_wrote_is_never_touched(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    stub_lrclib.status, stub_lrclib.body = NOT_FOUND
    lib = tmp_path / "lib"
    old = copy_track(lib, "Album", "01 Old.flac")
    copy_track(lib, "Album", "02 Keep.flac")
    kept = [lib / "Album" / "01 Old.lrc", lib / "Album" / "01 Old.txt"]
    for path in kept:
        path.write_bytes(FOREIGN)
    run_lib(run_cli, stub_lrclib, lib)
    before = [snap(path) for path in kept]
    rename(old)

    second = run_lib(run_cli, stub_lrclib, lib)

    assert second.returncode == 0, second.stderr
    assert [snap(path) for path in kept] == before
    counts = parse_counts(second.stdout)
    assert counts["removed_orphan"] == counts["orphan_left_edited"] == 0


@pytest.mark.parametrize("origin", [ORIGIN_PROVED, ORIGIN_TIMED])
def test_a_proved_or_timed_old_name_file_is_never_touched(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli, origin: str
) -> None:
    lib, old, _ = two_tracks(tmp_path, stub_lrclib, run_cli)
    lrc = lib / "Album" / "01 Old.lrc"
    row = ledger_row(tmp_path, b"01 Old.lrc")
    assert row is not None
    conn = open_ledger(tmp_path)
    try:
        db.set_origin(conn, row[0], origin, row[1], row[2], row[3])
    finally:
        conn.close()
    before = snap(lrc)
    rename(old)

    second = run_lib(run_cli, stub_lrclib, lib)

    assert second.returncode == 0, second.stderr
    assert snap(lrc) == before
    assert ledger_row(tmp_path, b"01 Old.lrc") is not None
    assert parse_counts(second.stdout)["removed_orphan"] == 0


def test_a_row_whose_file_is_gone_is_dropped_silently(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib, old, _ = two_tracks(tmp_path, stub_lrclib, run_cli)
    (lib / "Album" / "01 Old.lrc").unlink()
    rename(old)

    second = run_lib(run_cli, stub_lrclib, lib)

    assert second.returncode == 0, second.stderr
    assert ledger_row(tmp_path, b"01 Old.lrc") is None
    counts = parse_counts(second.stdout)
    assert counts["removed_orphan"] == counts["orphan_left_edited"] == 0


def _exclude(lib: Path, old: Path) -> dict[str, str]:
    return {"PLYRIX_EXCLUDES": json.dumps(["Album/01 Old.flac"])}


def _settle(lib: Path, old: Path) -> dict[str, str]:
    old.touch()
    return {"PLYRIX_WATCH_SETTLE": "3600"}


def _symlink(lib: Path, old: Path) -> dict[str, str]:
    target = lib / "Other" / "real.flac"
    target.parent.mkdir()
    old.replace(target)
    old.symlink_to(target)
    return {}


def _stem_collision(lib: Path, old: Path) -> dict[str, str]:
    copy_track(lib, "Album", "01 Old.mp3")
    return {}


@pytest.mark.parametrize("skip", [_exclude, _settle, _symlink, _stem_collision])
def test_audio_the_walk_skips_still_counts_as_present(
    tmp_path: Path,
    stub_lrclib: StubLrclib,
    run_cli: RunCli,
    skip: Callable[[Path, Path], dict[str, str]],
) -> None:
    lib, old, _ = two_tracks(tmp_path, stub_lrclib, run_cli)
    lrc = lib / "Album" / "01 Old.lrc"
    before = snap(lrc)
    env = skip(lib, old)

    second = run_lib(run_cli, stub_lrclib, lib, **env)

    assert second.returncode == 0, second.stderr
    assert snap(lrc) == before
    assert ledger_row(tmp_path, b"01 Old.lrc") is not None
    assert parse_counts(second.stdout)["removed_orphan"] == 0


def test_a_folder_left_with_no_audio_is_never_cleaned(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib, old, keep = two_tracks(tmp_path, stub_lrclib, run_cli)
    other = copy_track(lib, "Other", "03 Other.flac")
    run_lib(run_cli, stub_lrclib, lib)
    lrcs = sorted((lib / "Album").glob("*.lrc"))
    before = [snap(path) for path in lrcs]
    rows = ledger_rows(tmp_path)
    old.unlink()
    keep.unlink()

    second = run_lib(run_cli, stub_lrclib, lib)

    assert second.returncode == 0, second.stderr
    assert [snap(path) for path in lrcs] == before
    assert ledger_rows(tmp_path) == rows
    assert other.exists()
    assert parse_counts(second.stdout)["removed_orphan"] == 0


def test_a_folder_that_cannot_be_listed_is_never_cleaned(
    tmp_path: Path,
    stub_lrclib: StubLrclib,
    run_cli: RunCli,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, old, _ = two_tracks(tmp_path, stub_lrclib, run_cli)
    rename(old)
    rows = ledger_rows(tmp_path)
    conn = open_ledger(tmp_path)

    def refuse(path: object) -> NoReturn:
        raise PermissionError(errno.EACCES, "no")

    monkeypatch.setattr(os, "scandir", refuse)
    root = os.path.realpath(os.fsencode(lib))
    try:
        reaped = removal.reap_orphans(conn, root, os.path.join(root, b"Album"), False)
    finally:
        conn.close()

    assert reaped == removal.Removals()
    assert ledger_rows(tmp_path) == rows
    assert (lib / "Album" / "01 Old.lrc").exists()


def test_a_non_utf8_old_name_is_removed(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    odd = copy_track(lib, "Album", os.fsdecode(b"\xff old.flac"))
    copy_track(lib, "Album", "02 Keep.flac")
    first = run_lib(run_cli, stub_lrclib, lib)
    assert first.returncode == 0, first.stderr
    assert ledger_row(tmp_path, b"\xff old.lrc") is not None
    rename(odd, "new.flac")

    second = run_cli(["run", lib, "--verbose"], env={"PLYRIX_LRCLIB_URL": stub_lrclib.base_url})

    assert second.returncode == 0, second.stderr
    assert not (lib / "Album" / os.fsdecode(b"\xff old.lrc")).exists()
    assert ledger_row(tmp_path, b"\xff old.lrc") is None
    assert parse_counts(second.stdout)["removed_orphan"] == 1
    assert b"removed_orphan " + show(b"Album/\xff old.lrc").encode() in second.stdout
    second.stdout.decode("ascii")


def test_a_dry_run_counts_what_it_would_remove_and_removes_nothing(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib, old, _ = two_tracks(tmp_path, stub_lrclib, run_cli)
    rename(old)
    files = sorted((lib / "Album").iterdir())
    before = [snap(path) for path in files]
    ledger = snap(state_db_path(tmp_path))
    rows = ledger_rows(tmp_path)

    proc = run_cli(["run", lib, "--dry-run"], env={"PLYRIX_LRCLIB_URL": stub_lrclib.base_url})

    assert proc.returncode == 0, proc.stderr
    assert parse_counts(proc.stdout)["removed_orphan"] == 1
    assert sorted((lib / "Album").iterdir()) == files
    assert [snap(path) for path in files] == before
    assert snap(state_db_path(tmp_path)) == ledger
    assert ledger_rows(tmp_path) == rows


def test_a_file_changed_after_listing_is_left(
    tmp_path: Path,
    stub_lrclib: StubLrclib,
    run_cli: RunCli,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, old, _ = two_tracks(tmp_path, stub_lrclib, run_cli)
    lrc = lib / "Album" / "01 Old.lrc"
    rename(old)
    real = db.owned_under

    def list_then_edit(*args: Any, **kwargs: Any) -> Any:
        found = real(*args, **kwargs)
        lrc.write_bytes(b"[00:01.00] edited a moment later\n")
        return found

    monkeypatch.setattr(db, "owned_under", list_then_edit)
    conn = open_ledger(tmp_path)
    root = os.path.realpath(os.fsencode(lib))
    try:
        reaped = removal.reap_orphans(conn, root, os.path.join(root, b"Album"), False)
    finally:
        conn.close()

    assert [os.path.basename(path) for path in reaped.left_edited] == [b"01 Old.lrc"]
    assert reaped.removed == reaped.failed == []
    assert lrc.read_bytes() == b"[00:01.00] edited a moment later\n"
    assert ledger_row(tmp_path, b"01 Old.lrc") is None


def in_process(
    tmp_path: Path, stub: StubLrclib, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Settings, Path]:
    """Run in this process over 01 Old and 02 Keep, ready for a rename and a second run."""
    settings = settings_for(tmp_path, stub, monkeypatch)
    lib = tmp_path / "lib"
    old = copy_track(lib, "Album", "01 Old.flac")
    copy_track(lib, "Album", "02 Keep.flac")
    counts = pipeline.run(settings, os.fsencode(lib))
    assert counts.failed() == 0
    return lib, settings, old


def sidecar_paths(settings: Settings) -> list[bytes]:
    with sqlite3.connect(settings.state_db) as conn:
        return sorted(row[0] for row in conn.execute("SELECT path FROM sidecars"))


def test_a_failed_unlink_keeps_the_row_and_counts_write_failed(
    tmp_path: Path, stub_lrclib: StubLrclib, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib, settings, old = in_process(tmp_path, stub_lrclib, monkeypatch)
    rename(old)
    monkeypatch.setattr(sidecars, "remove_checked", lambda *_: sidecars.Removal.FAILED)

    counts = pipeline.run(settings, os.fsencode(lib))

    assert counts.write_failed == 1
    assert counts.failed() == 1
    assert counts.removed_orphan == 0
    assert (lib / "Album" / "01 Old.lrc").exists()
    assert any(path.endswith(b"01 Old.lrc") for path in sidecar_paths(settings))


def test_a_chmod_during_the_check_keeps_the_row_and_reports_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A permissions job that touches plyrix's file mid-check must not make plyrix disown it."""
    lib = tmp_path / "lib"
    album = lib / "Album"
    album.mkdir(parents=True)
    (album / "t.flac").write_bytes(b"audio")
    lrc = album / "t.lrc"
    data = b"[00:01.00] plyrix bytes\n"
    lrc.write_bytes(data)
    conn = db.connect(tmp_path / "state.db")
    run_id = db.begin_run(conn, "0")
    seen = lrc.stat()
    digest = hashlib.sha256(data).hexdigest()
    db.adopt(
        conn,
        bytes(lrc),
        Kind.LRC,
        digest,
        seen.st_size,
        seen.st_mtime_ns,
        ORIGIN_WRITTEN,
        7,
        "d",
        run_id,
    )
    real_read = os.read
    real_held = sidecars._hash_held
    held_states: list[os.stat_result | None] = []

    # The chmod lands while the file is read, so the hash itself says the file moved.
    def chmod_on_first_read(descriptor: int, size: int) -> bytes:
        if os.fstat(descriptor).st_ino == lrc.stat().st_ino:
            monkeypatch.setattr(os, "read", real_read)
            lrc.chmod(0o640)
        return real_read(descriptor, size)

    def spied_held(dest: bytes) -> tuple[str, os.stat_result | None] | None:
        held = real_held(dest)
        if held is not None and dest == bytes(lrc):
            held_states.append(held[1])
        return held

    monkeypatch.setattr(os, "read", chmod_on_first_read)
    monkeypatch.setattr(sidecars, "_hash_held", spied_held)

    result = removal.remove_under(conn, os.fsencode(lib), os.fsencode(album), False)

    assert result.failed == [bytes(lrc)]
    assert result.left_edited == []
    assert lrc.read_bytes() == data
    assert db.owned_row(conn, bytes(lrc)) is not None
    assert held_states == [None]


def test_a_second_run_after_cleanup_changes_nothing(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib, old, _ = two_tracks(tmp_path, stub_lrclib, run_cli)
    rename(old)
    second = run_lib(run_cli, stub_lrclib, lib)
    assert parse_counts(second.stdout)["removed_orphan"] == 1
    files = sorted((lib / "Album").iterdir())
    before = [snap(path) for path in files]
    rows = ledger_rows(tmp_path)

    third = run_lib(run_cli, stub_lrclib, lib)

    counts = parse_counts(third.stdout)
    assert counts["removed_orphan"] == counts["orphan_left_edited"] == 0
    assert sorted((lib / "Album").iterdir()) == files
    assert [snap(path) for path in files] == before
    assert ledger_rows(tmp_path) == rows


def test_an_unready_music_root_is_never_cleaned(
    tmp_path: Path, stub_lrclib: StubLrclib, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib, settings, old = in_process(tmp_path, stub_lrclib, monkeypatch)
    lrc = lib / "Album" / "01 Old.lrc"
    before = snap(lrc)
    rename(old)
    root = os.path.realpath(os.fsencode(lib))
    real = walker.holds_anything
    monkeypatch.setattr(walker, "holds_anything", lambda path: path != root and real(path))

    counts = pipeline.run(settings, os.fsencode(lib))

    assert counts.removed_orphan == 0
    assert snap(lrc) == before
    assert any(path.endswith(b"01 Old.lrc") for path in sidecar_paths(settings))

    monkeypatch.setattr(walker, "holds_anything", real)
    empty = tmp_path / "empty"
    empty.mkdir()
    conn = db.connect(settings.state_db)
    try:
        reaped = removal.reap_orphans(conn, os.fsencode(empty), os.path.join(root, b"Album"), False)
        reaped_dry = removal.reap_orphans(
            conn, os.fsencode(empty), os.path.join(root, b"Album"), True
        )
    finally:
        conn.close()

    assert reaped == reaped_dry == removal.Removals()
    assert snap(lrc) == before
    assert any(path.endswith(b"01 Old.lrc") for path in sidecar_paths(settings))


def test_holds_anything_says_whether_a_folder_lists_an_entry(tmp_path: Path) -> None:
    full = tmp_path / "full"
    full.mkdir()
    (full / "a").write_bytes(b"x")
    empty = tmp_path / "empty"
    empty.mkdir()

    assert walker.holds_anything(os.fsencode(full)) is True
    assert walker.holds_anything(os.fsencode(empty)) is False
    assert walker.holds_anything(os.fsencode(tmp_path / "missing")) is False
    assert walker.holds_anything(os.fsencode(full / "a")) is False


def test_a_lidarr_rename_of_every_track_leaves_only_the_new_names(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    old = [copy_track(lib, "Album", name) for name in ("01 A.flac", "02 B.flac", "03 C.flac")]
    audio = [sha(path) for path in old]
    first = run_lib(run_cli, stub_lrclib, lib)
    assert first.returncode == 0, first.stderr
    folder = lib / "Album"
    edited = folder / "02 B.lrc"
    edited.write_bytes(b"[00:01.00] someone's own words\n")
    foreign = folder / "03 C.txt"
    foreign.write_bytes(FOREIGN)
    kept = snap(edited), snap(foreign)
    new = [
        path.rename(folder / name)
        for path, name in zip(old, ("01 Alpha.flac", "02 Beta.flac", "03 Gamma.flac"), strict=True)
    ]
    queue(tmp_path, *new)

    proc = run_cli(["drain"], env=env_for(lib, stub_lrclib))

    assert proc.returncode == 0, proc.stderr
    assert sorted(path.name for path in folder.glob("*.lrc")) == [
        "01 Alpha.lrc",
        "02 B.lrc",
        "02 Beta.lrc",
        "03 Gamma.lrc",
    ]
    assert not (folder / "01 A.lrc").exists()
    assert not (folder / "03 C.lrc").exists()
    assert (snap(edited), snap(foreign)) == kept
    assert [sha(path) for path in new] == audio


def test_a_renamed_album_folder_keeps_its_lyric_files(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib, _, _ = two_tracks(tmp_path, stub_lrclib, run_cli)
    before = {path.name: path.read_bytes() for path in (lib / "Album").glob("*.lrc")}
    rows = ledger_rows(tmp_path)
    (lib / "Album").rename(lib / "Album (2011)")

    second = run_lib(run_cli, stub_lrclib, lib)

    assert second.returncode == 0, second.stderr
    counts = parse_counts(second.stdout)
    assert counts["removed_orphan"] == counts["orphan_left_edited"] == 0
    assert {path.name: path.read_bytes() for path in (lib / "Album (2011)").glob("*.lrc")} == before
    assert {row[3] for row in rows} <= {row[3] for row in ledger_rows(tmp_path)}


def test_a_drain_and_cleanup_share_one_root_check(
    tmp_path: Path, stub_lrclib: StubLrclib, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib, settings, old = in_process(tmp_path, stub_lrclib, monkeypatch)
    folder = lib / "Album"
    before = {path: snap(path) for path in folder.glob("*.lrc")}
    rows = sidecar_paths(settings)
    new = [rename(old), folder / "02 Keep.flac"]
    queued = spool.put(hook.spool_folder(settings), lidarr_env(added=new))
    monkeypatch.setattr(walker, "holds_anything", lambda _path: False)

    counts = hook.drain_spool(settings)

    assert counts.stopped == hook.ROOT
    assert counts.message == hook.ROOT_UNAVAILABLE
    assert counts.left == 1
    assert queued.exists()
    assert {path: snap(path) for path in before} == before
    assert sidecar_paths(settings) == rows
