"""plyrix health: the one-line verdict on the watcher's health file, and its 0 or 1 exit."""

import time
from pathlib import Path

from conftest import RunCli, state_db_path
from plyrix import health, report


def _env(tmp_path: Path) -> dict[str, str]:
    library = tmp_path / "library"
    library.mkdir(exist_ok=True)
    return {"PLYRIX_MUSIC_ROOT": str(library), "PLYRIX_LRCLIB_URL": "http://127.0.0.1:1"}


def _plant(tmp_path: Path, heartbeat: float) -> None:
    folder = state_db_path(tmp_path).parent
    folder.mkdir(parents=True, exist_ok=True)
    snapshot = health.Snapshot(heartbeat=heartbeat, started_at=heartbeat, mode="inotify")
    report.write(folder / "watch-health.json", health.payload(snapshot))


def test_plyrix_health_judges_the_file_beside_the_state_database(
    tmp_path: Path, run_cli: RunCli
) -> None:
    env = _env(tmp_path)

    result = run_cli(["health"], env)
    assert result.returncode == 1
    assert result.stdout.decode().splitlines() == [health.NO_FILE]
    assert result.stderr == b""

    _plant(tmp_path, time.time())
    result = run_cli(["health"], env)
    lines = result.stdout.decode().splitlines()
    assert result.returncode == 0
    assert len(lines) == 1
    assert lines[0].startswith("ok mode=inotify heartbeat=")
    assert result.stderr == b""

    _plant(tmp_path, time.time() - 300)
    result = run_cli(["health"], env)
    lines = result.stdout.decode().splitlines()
    assert result.returncode == 1
    assert len(lines) == 1
    assert lines[0].endswith("(heartbeat is stale)")
    assert result.stderr == b""
