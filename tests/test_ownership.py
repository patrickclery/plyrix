"""OPS-04: each lyric file matches the audio beside it in mode always, and in owner and group
when the process may.
"""

import stat
from pathlib import Path

from conftest import RunCli, StubLrclib, copy_track, run_lib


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
