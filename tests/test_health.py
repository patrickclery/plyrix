"""plyrix health: the one-line verdict on the watcher's health file, and its 0 or 1 exit."""

import json
import math
import os
import re
import time
from pathlib import Path

import pytest

from conftest import CANARY, RunCli, state_db_path
from plyrix import health, report

README = Path(__file__).parent.parent / "README.md"
NOW = 1_000_000.0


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


def _snapshot(age: float, **fields: object) -> health.Snapshot:
    return health.Snapshot(
        heartbeat=NOW - age,
        started_at=NOW - 1000,
        mode=str(fields.pop("mode", "inotify")),
        **fields,  # type: ignore[arg-type]
    )


def test_a_fresh_heartbeat_is_healthy_and_names_the_mode() -> None:
    assert health.judge(_snapshot(12.7, mode="poll"), NOW) == (
        True,
        "ok mode=poll heartbeat=12s queue=0 watch_missed=0",
    )


def test_the_heartbeat_is_stale_at_exactly_120_seconds() -> None:
    assert health.judge(_snapshot(119.9), NOW) == (
        True,
        "ok mode=inotify heartbeat=119s queue=0 watch_missed=0",
    )
    stale = (
        False,
        "unhealthy mode=inotify heartbeat=120s queue=0 watch_missed=0 (heartbeat is stale)",
    )
    assert health.judge(_snapshot(120.0), NOW) == stale
    assert health.judge(_snapshot(120.1), NOW) == stale


def test_a_heartbeat_from_the_future_counts_as_fresh() -> None:
    assert health.judge(_snapshot(-50.0), NOW) == (
        True,
        "ok mode=inotify heartbeat=0s queue=0 watch_missed=0",
    )


def test_a_stopped_watcher_is_unhealthy() -> None:
    healthy, line = health.judge(_snapshot(1.0, stopped=True, queue_depth=3), NOW)

    assert not healthy
    assert (
        line == "unhealthy mode=inotify heartbeat=1s queue=3 watch_missed=0 (the watcher stopped)"
    )


def _valid() -> dict[str, object]:
    return health.payload(_snapshot(5.0))


def _with(**changes: object) -> bytes:
    return json.dumps({**_valid(), **changes}).encode()


@pytest.mark.parametrize(
    "data",
    [
        b"\xff\xfe not utf-8",
        b"not json",
        b"[]",
        _with(health_version=2),
        _with(health_version=True),
        _with(mode="telepathy"),
        _with(heartbeat="now"),
        _with(heartbeat=True),
        b'{"health_version": 1, "mode": "poll", "started_at": 1, "heartbeat": 1'
        + b"0" * 400
        + b"}",
        b'{"health_version": 1, "mode": "poll", "started_at": 1, "heartbeat": 1, "covered_until": 1'
        + b"0" * 400
        + b"}",
        b"[" * 100000,
        b'{"health_version": 1, "mode": "poll", "started_at": 1, "heartbeat": NaN}',
        b'{"health_version": 1, "mode": "poll", "started_at": 1, "heartbeat": 1e999}',
        _with(queue_depth=-1),
        _with(queue_depth=True),
        _with(watch_missed=1.5),
        _with(stopped="yes"),
        _with(breaker="half"),
        _with(breaker=1),
        _with(last_drain={"at": 1.0, "exit": 0, "drained": 1, "written": 1}),
        _with(last_drain=[]),
        _with(last_audit=[]),
        _with(last_audit={"at": 1.0}),
        _with(last_audit={"at": 1.0, "missed": -1}),
        _with(last_audit={"at": 1.0, "missed": True}),
    ],
)
def test_parse_refuses_what_it_cannot_trust(data: bytes) -> None:
    assert health.parse(data) is None


def test_parse_ignores_unknown_keys_and_defaults_absent_ones() -> None:
    data = json.dumps(
        {"health_version": 1, "heartbeat": 5, "started_at": 1.5, "mode": "degraded", "extra": [1]}
    ).encode()

    assert health.parse(data) == health.Snapshot(heartbeat=5.0, started_at=1.5, mode="degraded")


def test_the_payload_round_trips_through_parse() -> None:
    snapshot = health.Snapshot(
        heartbeat=10.5,
        started_at=2.0,
        mode="poll",
        stopped=True,
        last_event=9.0,
        queue_depth=4,
        oldest_entry_age=7.5,
        last_drain=health.Drain(at=8.0, exit=75, drained=2, written=3, waiting=1),
        watch_missed=6,
        breaker="open",
    )

    assert health.parse(json.dumps(health.payload(snapshot)).encode()) == snapshot
    assert not math.isnan(snapshot.heartbeat)


def test_last_retry_round_trips() -> None:
    snapshot = health.Snapshot(
        heartbeat=10.5,
        started_at=2.0,
        mode="inotify",
        last_retry=health.Retry(at=9.0, exit=1, not_in_plex=2),
    )

    assert health.parse(json.dumps(health.payload(snapshot)).encode()) == snapshot
    plain = health.Snapshot(heartbeat=1.0, started_at=0.0, mode="inotify")
    assert health.payload(plain)["last_retry"] is None
    assert health.parse(json.dumps(health.payload(plain)).encode()) == plain


def test_health_exits_1_with_one_line_when_no_watcher_has_run(
    tmp_path: Path, run_cli: RunCli
) -> None:
    result = run_cli(["health"], _env(tmp_path))

    assert result.returncode == 1
    assert result.stdout.decode().splitlines() == [health.NO_FILE]


def test_health_exits_1_not_2_when_settings_do_not_load(run_cli: RunCli) -> None:
    result = run_cli(["health"])

    assert result.returncode == 1
    lines = result.stdout.decode().splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("unhealthy (")


@pytest.mark.parametrize("hostile", ["too_large", "symlink", "fifo"])
def test_health_exits_1_for_a_file_too_large_a_symlink_or_a_fifo(
    tmp_path: Path, run_cli: RunCli, hostile: str
) -> None:
    folder = state_db_path(tmp_path).parent
    folder.mkdir(parents=True)
    target = folder / "watch-health.json"
    if hostile == "too_large":
        valid = json.dumps(_valid()).encode()
        target.write_bytes(valid + b" " * (health.MAX_BYTES + 1 - len(valid)))
    elif hostile == "symlink":
        real = tmp_path / "elsewhere.json"
        real.write_text(json.dumps(health.payload(health.Snapshot(time.time(), 0.0, "poll"))))
        target.symlink_to(real)
    else:
        os.mkfifo(target)

    result = run_cli(["health"], _env(tmp_path))

    assert result.returncode == 1
    assert result.stdout.decode().splitlines() == [health.NO_FILE]


def test_the_health_line_holds_no_path(tmp_path: Path, run_cli: RunCli) -> None:
    library = tmp_path / CANARY
    library.mkdir()
    env = {**_env(tmp_path), "PLYRIX_MUSIC_ROOT": str(library)}
    _plant(tmp_path, time.time())

    result = run_cli(["health"], env)

    assert result.returncode == 0
    assert CANARY.encode() not in result.stdout + result.stderr
    assert str(tmp_path).encode() not in result.stdout + result.stderr


def test_readme_health_section_names_exactly_its_exit_codes() -> None:
    readme = README.read_text(encoding="utf-8")
    section = readme.split("### Health check\n", 1)[1].split("\n## ", 1)[0]
    assert "plyrix health" in section
    assert "watch-health.json" in section
    codes = section.split("### Health exit codes", 1)[1].split("\n#", 1)[0]
    assert set(re.findall(r"^\| (\d+) \|", codes, re.MULTILINE)) == {"0", "1"}


def test_an_ok_line_says_catching_up_until_the_scan_finishes() -> None:
    pending = health.Snapshot(heartbeat=NOW, started_at=NOW, mode="inotify", caught_up=False)
    done = health.Snapshot(heartbeat=NOW, started_at=NOW, mode="inotify", caught_up=True)

    healthy, line = health.judge(pending, NOW)
    assert healthy and line.startswith("ok ") and line.endswith(" (catching up)")

    healthy, line = health.judge(done, NOW)
    assert healthy and "catching up" not in line

    stale = health.Snapshot(heartbeat=NOW - 500, started_at=NOW, mode="inotify", caught_up=False)
    healthy, line = health.judge(stale, NOW)
    assert not healthy and "catching up" not in line


def test_inotify_mode_with_a_missed_folder_in_the_last_audit_is_unhealthy() -> None:
    audit = health.Audit(at=NOW - 30, missed=3)
    snapshot = _snapshot(5.0, watch_missed=3, last_audit=audit)

    healthy, line = health.judge(snapshot, NOW)

    assert not healthy
    assert line.startswith("unhealthy mode=inotify ")
    assert "watch_missed=3" in line
    assert "the last audit found changed folders the watch missed: 3" in line
    assert "watch_mode (PLYRIX_WATCH_MODE)" in line
    assert "\n" not in line


def test_a_clean_last_audit_is_healthy_whatever_the_count_so_far() -> None:
    snapshot = _snapshot(5.0, watch_missed=3, last_audit=health.Audit(at=NOW - 30, missed=0))

    assert health.judge(snapshot, NOW)[0] is True


def test_a_stale_or_stopped_watcher_names_that_before_the_audit() -> None:
    audit = health.Audit(at=NOW - 30, missed=2)

    assert health.judge(_snapshot(500.0, last_audit=audit), NOW)[1].endswith("(heartbeat is stale)")
    stopped = _snapshot(5.0, stopped=True, last_audit=audit)
    assert health.judge(stopped, NOW)[1].endswith("(the watcher stopped)")


@pytest.mark.parametrize("mode", ["poll", "degraded"])
def test_poll_mode_ignores_the_audit_count(mode: str) -> None:
    audit = health.Audit(at=NOW - 30, missed=4)

    healthy, line = health.judge(_snapshot(5.0, mode=mode, watch_missed=4, last_audit=audit), NOW)

    assert healthy
    assert line.startswith(f"ok mode={mode} ")


def test_the_last_audit_round_trips_through_parse() -> None:
    snapshot = _snapshot(5.0, last_audit=health.Audit(at=NOW - 30.5, missed=2))

    parsed = health.parse(json.dumps(health.payload(snapshot)).encode())

    assert parsed == snapshot
    assert parsed is not None and parsed.last_audit == health.Audit(at=NOW - 30.5, missed=2)
    assert health.parse(json.dumps(health.payload(_snapshot(5.0))).encode()) == _snapshot(5.0)
