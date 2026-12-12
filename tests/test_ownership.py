"""OPS-04: each lyric file matches the audio beside it in mode always, and in owner and group
when the process may.
"""

import errno
import os
import stat
from pathlib import Path

import pytest

from conftest import RunCli, StubLrclib, copy_track, parse_counts, run_lib, settings_for
from plyrix import pipeline, sidecars
from plyrix.domain import Track


def test_a_run_gives_each_lyric_file_its_audio_mode(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    lib = tmp_path / "lib"
    first = copy_track(lib, name="a.flac")
    second = copy_track(lib, name="b.flac")
    first.chmod(0o640)
    second.chmod(0o600)

    proc = run_lib(run_cli, stub_lrclib, lib)

    assert proc.returncode == 0, proc.stderr
    for audio, mode in ((first, 0o640), (second, 0o600)):
        sidecar = audio.with_suffix(".lrc")
        assert sidecar.exists()
        assert stat.S_IMODE(sidecar.stat().st_mode) == mode


def unmatchable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the audio look owned by a user and a group this process can never give a file to."""
    real = sidecars._audio_attributes
    foreign_uid = os.getuid() + 1
    foreign_gid = max([*os.getgroups(), os.getgid()]) + 1

    def foreign(track: Track) -> os.stat_result | None:
        found = real(track)
        if found is None:
            return None
        return os.stat_result(
            (
                found.st_mode,
                found.st_ino,
                found.st_dev,
                found.st_nlink,
                foreign_uid,
                foreign_gid,
                found.st_size,
                int(found.st_atime),
                int(found.st_mtime),
                int(found.st_ctime),
            )
        )

    monkeypatch.setattr(sidecars, "_audio_attributes", foreign)


def temps_in(directory: Path) -> list[str]:
    return [path.name for path in directory.iterdir() if path.name.endswith(".part")]


def test_matching_ids_make_no_chown_call(
    tmp_path: Path, stub_lrclib: StubLrclib, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = tmp_path / "lib"
    audio = copy_track(lib)
    calls: list[tuple[int, int, int]] = []
    real = os.fchown

    def spy(descriptor: int, uid: int, gid: int) -> None:
        calls.append((descriptor, uid, gid))
        real(descriptor, uid, gid)

    monkeypatch.setattr(os, "fchown", spy)

    counts = pipeline.run(settings_for(tmp_path, stub_lrclib, monkeypatch), os.fsencode(lib))

    assert audio.with_suffix(".lrc").exists()
    assert calls == []
    assert counts.owner_not_matched == 0


def test_owner_and_group_matched_by_an_unprivileged_user(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    others = [gid for gid in os.getgroups() if gid != os.getgid()]
    if not others:
        reason = "this user has no supplementary group to give a file"
        if os.environ.get("GITHUB_ACTIONS") == "true":
            pytest.fail(reason)
        pytest.skip(reason)
    lib = tmp_path / "lib"
    audio = copy_track(lib)
    os.chown(audio, -1, others[0])

    proc = run_lib(run_cli, stub_lrclib, lib)

    assert proc.returncode == 0, proc.stderr
    found = audio.with_suffix(".lrc").stat()
    assert (found.st_uid, found.st_gid) == (os.getuid(), others[0])
    assert parse_counts(proc.stdout)["owner_not_matched"] == 0


@pytest.mark.skipif(os.geteuid() == 0, reason="root may chown, and the as-root test covers it")
def test_a_refused_chown_still_writes_and_is_counted(
    tmp_path: Path, stub_lrclib: StubLrclib, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = tmp_path / "lib"
    audio = copy_track(lib)
    audio.chmod(0o640)
    unmatchable(monkeypatch)

    counts = pipeline.run(settings_for(tmp_path, stub_lrclib, monkeypatch), os.fsencode(lib))

    sidecar = audio.with_suffix(".lrc")
    assert sidecar.exists()
    assert stat.S_IMODE(sidecar.stat().st_mode) == 0o640
    assert counts.owner_not_matched == 1
    assert counts.written_lrc == 1
    assert counts.write_failed == 0
    assert temps_in(lib / "Album") == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root may chown, and the as-root test covers it")
def test_a_name_taken_during_publish_counts_no_owner_mismatch(
    tmp_path: Path, stub_lrclib: StubLrclib, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = tmp_path / "lib"
    audio = copy_track(lib)
    foreign = audio.with_suffix(".lrc")
    unmatchable(monkeypatch)
    real = sidecars._match_attributes

    def take_the_name(descriptor: int, found: os.stat_result, log: sidecars.PublishLog) -> None:
        real(descriptor, found, log)
        foreign.write_bytes(b"another writer's lyrics\n")

    monkeypatch.setattr(sidecars, "_match_attributes", take_the_name)

    counts = pipeline.run(settings_for(tmp_path, stub_lrclib, monkeypatch), os.fsencode(lib))

    assert counts.owner_not_matched == 0
    assert counts.blocked_foreign == 1
    assert counts.written_lrc == 0
    assert foreign.read_bytes() == b"another writer's lyrics\n"
    assert temps_in(lib / "Album") == []


@pytest.mark.parametrize("code", [errno.EPERM, errno.ENOSYS, errno.EOPNOTSUPP])
def test_a_refused_chmod_still_writes_and_is_counted_once(
    code: int, tmp_path: Path, stub_lrclib: StubLrclib, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = tmp_path / "lib"
    audio = copy_track(lib)
    unmatchable(monkeypatch)

    def refused(_descriptor: int, _mode: int) -> None:
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(os, "fchmod", refused)

    counts = pipeline.run(settings_for(tmp_path, stub_lrclib, monkeypatch), os.fsencode(lib))

    assert audio.with_suffix(".lrc").exists()
    assert counts.written_lrc == 1
    assert counts.write_failed == 0
    assert counts.owner_not_matched == 1
    assert temps_in(lib / "Album") == []


def test_an_unexpected_chmod_error_fails_the_sidecar(
    tmp_path: Path, stub_lrclib: StubLrclib, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = tmp_path / "lib"
    audio = copy_track(lib)

    def broken(_descriptor: int, _mode: int) -> None:
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    monkeypatch.setattr(os, "fchmod", broken)

    counts = pipeline.run(settings_for(tmp_path, stub_lrclib, monkeypatch), os.fsencode(lib))

    assert counts.write_failed == 1
    assert not audio.with_suffix(".lrc").exists()


def test_an_unexpected_chown_error_fails_the_sidecar(
    tmp_path: Path, stub_lrclib: StubLrclib, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = tmp_path / "lib"
    audio = copy_track(lib)
    unmatchable(monkeypatch)

    def broken(_descriptor: int, _uid: int, _gid: int) -> None:
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    monkeypatch.setattr(os, "fchown", broken)

    counts = pipeline.run(settings_for(tmp_path, stub_lrclib, monkeypatch), os.fsencode(lib))

    assert counts.write_failed == 1
    assert counts.owner_not_matched == 0
    assert not audio.with_suffix(".lrc").exists()
    assert temps_in(lib / "Album") == []


def test_owner_and_group_are_matched_as_root(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli
) -> None:
    if os.geteuid() != 0:
        reason = "needs root: CI runs this test under sudo in its own step"
        if os.environ.get("PLYRIX_ROOT_GATE") == "1":
            pytest.fail(reason)
        pytest.skip(reason)
    lib = tmp_path / "lib"
    audio = copy_track(lib)
    audio.chmod(0o640)
    os.chown(audio, 4242, 4243)

    proc = run_lib(run_cli, stub_lrclib, lib)

    assert proc.returncode == 0, proc.stderr
    found = audio.with_suffix(".lrc").stat()
    assert (found.st_uid, found.st_gid) == (4242, 4243)
    assert stat.S_IMODE(found.st_mode) == 0o640
    assert parse_counts(proc.stdout)["owner_not_matched"] == 0
