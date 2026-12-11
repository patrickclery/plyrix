"""Arrival gate: real inotify events on a library under tmp_path reach the spool and the drain.

It needs only a filesystem that delivers inotify events and a temporary folder, so it runs in
hosted CI and is selected with `-m inotify`. Where inotify delivers nothing it skips, except under
GITHUB_ACTIONS, where it fails, so hosted CI can never pass by skipping. It holds no tag values
and no lyric text.
"""

import os
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
import watchfiles

from conftest import (
    CANARY,
    RunCli,
    StubLrclib,
    cli_env,
    copy_track,
    parse_counts,
    sidecars_in,
    start_cli,
    state_db_path,
)
from plyrix import lidarr, spool, watch
from plyrix.cli import NOTICE

pytestmark = pytest.mark.inotify

Collect = Callable[[], list[lidarr.Event]]


@pytest.fixture(scope="module")
def inotify_works(tmp_path_factory: pytest.TempPathFactory) -> None:
    """Skip, or fail in hosted CI, when this filesystem delivers no inotify events."""
    folder = tmp_path_factory.mktemp("probe")
    stop = threading.Event()
    seen: list[set[tuple[watchfiles.Change, str]]] = []

    def listen() -> None:
        for changes in watchfiles.watch(
            str(folder), watch_filter=None, rust_timeout=200, stop_event=stop
        ):
            seen.append(changes)
            stop.set()

    thread = threading.Thread(target=listen, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not seen and time.monotonic() < deadline:
        (folder / "probe.flac").write_bytes(b"x")
        time.sleep(0.2)
    stop.set()
    thread.join(timeout=5)
    if not seen:
        message = "this filesystem delivers no inotify events"
        if os.environ.get("GITHUB_ACTIONS") == "true":
            pytest.fail(message)
        pytest.skip(message)


@contextmanager
def watch_spool(
    root: Path,
    spool_dir: Path,
    settle: float = 0.5,
    max_wait: float = 5.0,
    excludes: tuple[str, ...] = (),
) -> Iterator[Collect]:
    """Run the watcher over root in a thread, and yield a function giving what it has queued.

    The function waits until the queue has stayed unchanged for twice the settle time plus a
    second, and returns the queued events, oldest first.
    """
    stop = threading.Event()
    ready = threading.Event()
    problems: list[str] = []

    def say(message: str) -> None:
        if "watching" in message:
            ready.set()

    options = watch.Options(
        root=os.fsencode(os.path.realpath(root)),
        spool_dir=spool_dir,
        settle=settle,
        max_wait=max_wait,
        verbose=True,
        excludes=excludes,
    )
    events = watch.inotify_batches(options.root, stop, problems.append)
    thread = threading.Thread(
        target=watch.run,
        args=(options,),
        kwargs={
            "events": events,
            "clock": time.monotonic,
            "stop": stop,
            "say": say,
            "warn": problems.append,
        },
        daemon=True,
    )
    thread.start()
    assert ready.wait(10), "the watch did not start"

    def queued() -> list[Path]:
        return spool.entries(spool_dir)

    def collect() -> list[lidarr.Event]:
        quiet = 2 * settle + 1
        before = queued()
        changed = time.monotonic()
        while time.monotonic() - changed < quiet:
            time.sleep(0.1)
            now = queued()
            if now != before:
                before, changed = now, time.monotonic()
        events_found = [lidarr.parse(spool.read(path)) for path in before]
        return [event for event in events_found if event is not None]

    try:
        yield collect
    finally:
        stop.set()
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert problems == []


def test_a_copied_album_is_queued_once_and_drains_to_lyrics(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli, inotify_works: None
) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    spool_dir = state_db_path(tmp_path).parent / "lidarr-spool"
    with watch_spool(lib, spool_dir) as collect:
        tracks = [copy_track(lib, "Artist/Album", name) for name in ("01.flac", "02.flac")]
        queued = collect()
        assert len(queued) == 1
        assert sorted(queued[0].added) == sorted(str(track.resolve()) for track in tracks)
        assert queued[0].artist_path == str(tracks[0].resolve().parent)

        result = run_cli(
            ["drain"],
            {"PLYRIX_MUSIC_ROOT": str(lib), "PLYRIX_LRCLIB_URL": stub_lrclib.base_url},
        )
        assert result.returncode == 0, result.stderr
        assert parse_counts(result.stdout)["drained"] == 1
        assert sorted(sidecars_in(lib)) == sorted(track.with_suffix(".lrc") for track in tracks)
        assert spool.entries(spool_dir) == []

        assert collect() == []


def test_layouts_queue_each_audio_folder_once(tmp_path: Path, inotify_works: None) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    spool_dir = tmp_path / "spool"
    with watch_spool(lib, spool_dir) as collect:
        discs = [
            copy_track(lib, f"Artist/Album/{disc}", name)
            for disc in ("Disc 1", "Disc 2")
            for name in ("01.flac", "02.flac")
        ]
        flat = [copy_track(lib, "Flat/Album", name) for name in ("01.flac", "02.flac", "03.flac")]
        thumbnail = copy_track(lib, "@eaDir/01.flac", "SYNOFILE_THUMB_M.jpg")
        trash = copy_track(lib, ".Trash", "x.flac")
        queued = collect()

    by_folder = {event.artist_path: sorted(event.added) for event in queued}
    assert len(queued) == 3, by_folder
    for disc in ("Disc 1", "Disc 2"):
        folder = (lib / "Artist" / "Album" / disc).resolve()
        assert by_folder[str(folder)] == sorted(
            str(track.resolve()) for track in discs if track.parent.name == disc
        )
    assert by_folder[str(flat[0].resolve().parent)] == sorted(str(t.resolve()) for t in flat)
    assert not any("@eaDir" in folder or ".Trash" in folder for folder in by_folder)
    assert thumbnail.exists() and trash.exists()


WATCHING = "plyrix: watching music_root (PLYRIX_MUSIC_ROOT)"
SUMMARY = "plyrix: albums drained: "


def read_lines(proc: "subprocess.Popen[bytes]") -> list[str]:
    """Return a list that a thread fills with the process's stdout lines, so no test blocks."""
    lines: list[str] = []
    stream = proc.stdout
    assert stream is not None

    def read() -> None:
        for line in stream:
            lines.append(line.decode().rstrip("\n"))

    threading.Thread(target=read, daemon=True).start()
    return lines


def wait_for(lines: list[str], wanted: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if wanted():
            return True
        time.sleep(0.2)
    return wanted()


def test_a_copied_album_gets_lyrics_with_no_manual_run_and_the_watcher_goes_idle(
    tmp_path: Path, stub_lrclib: StubLrclib, inotify_works: None
) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    settle = 2
    proc = start_cli(
        tmp_path,
        ["watch"],
        {
            "PLYRIX_MUSIC_ROOT": str(lib),
            "PLYRIX_LRCLIB_URL": stub_lrclib.base_url,
            "PLYRIX_WATCH_SETTLE": str(settle),
            "PLYRIX_VERBOSE": "1",
        },
    )
    try:
        lines = read_lines(proc)
        assert wait_for(lines, lambda: WATCHING in lines, 20), lines

        tracks = [copy_track(lib, "Artist/Album", name) for name in ("01.flac", "02.flac")]
        tracks[1].chmod(0o640)
        lyrics = [track.with_suffix(".lrc") for track in tracks]
        assert wait_for(lines, lambda: all(path.exists() for path in lyrics), settle + 60), lines
        for track, lyric in zip(tracks, lyrics, strict=True):
            assert stat.S_IMODE(lyric.stat().st_mode) == stat.S_IMODE(track.stat().st_mode)
        assert wait_for(lines, lambda: any(line.startswith(SUMMARY) for line in lines), 30), lines
        assert spool.entries(state_db_path(tmp_path).parent / "lidarr-spool") == []

        time.sleep(2 * settle + 2)
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=30) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    stderr = proc.stderr.read().decode() if proc.stderr else ""
    assert [line for line in lines if line.startswith("queued ")] == ["queued Artist/Album"]
    assert [line for line in lines if line.startswith(SUMMARY)] == [
        f"{SUMMARY}1, lyric files written: 2"
    ]
    assert stderr.splitlines() == [NOTICE]
    assert CANARY not in stderr
    assert not any(CANARY in line for line in lines)


def test_sigint_stops_the_watcher_with_exit_0(
    tmp_path: Path, stub_lrclib: StubLrclib, inotify_works: None
) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    env = {
        "PLYRIX_MUSIC_ROOT": str(lib),
        "PLYRIX_LRCLIB_URL": stub_lrclib.base_url,
        "PLYRIX_WATCH_SETTLE": "1",
        "PLYRIX_VERBOSE": "1",
    }
    # Its own session, so a signal to its group reaches the watcher and not pytest.
    proc = subprocess.Popen(
        [Path(sys.executable).parent / "plyrix", "watch"],
        env=cli_env(tmp_path, env),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        lines = read_lines(proc)
        assert wait_for(lines, lambda: WATCHING in lines, 20), lines
        copy_track(lib, "Artist/Album", "01.flac")
        assert wait_for(lines, lambda: "queued Artist/Album" in lines, 30), lines

        os.killpg(proc.pid, signal.SIGINT)
        assert proc.wait(timeout=30) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    stderr = proc.stderr.read().decode() if proc.stderr else ""
    assert stderr.splitlines() == [NOTICE]
