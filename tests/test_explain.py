"""TRU-02: plyrix explain shows why one track did or did not get lyrics, and changes nothing.

Every command runs in a child through run_cli, as the command installs the write tripwire, which
is process-wide and can't be undone in the pytest process.
"""

from pathlib import Path

from conftest import RunCli, StubLrclib, copy_track

NOT_FOUND: tuple[int, object] = (404, {"name": "TrackNotFound"})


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
