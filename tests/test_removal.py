"""TRU-01: a run or drain removes the lyric files plyrix wrote under a renamed track's old name."""

import hashlib
import os
from pathlib import Path

from conftest import (
    RunCli,
    StubLrclib,
    copy_track,
    ledger_rows,
    nonzero,
    run_lib,
)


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
