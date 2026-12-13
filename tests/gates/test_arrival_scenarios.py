"""Arrival gate: real inotify events on a library under tmp_path reach the spool and the drain.

It needs only a filesystem that delivers inotify events and a temporary folder, so it runs in
hosted CI and is selected with `-m inotify`. Where inotify delivers nothing it skips, except under
GITHUB_ACTIONS, where it fails, so hosted CI can never pass by skipping. It holds no tag values
and no lyric text.
"""

import os
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
import watchfiles

from conftest import (
    CANARY,
    FIXTURES,
    RunCli,
    StubLrclib,
    StubPlex,
    cli_env,
    copy_track,
    parse_counts,
    plex_track,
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
    problems: list[str] | None = None,
    tolerate: str = "",
) -> Iterator[Collect]:
    """Run the watcher over root in a thread, and yield a function giving what it has queued.

    The function waits until the queue has stayed unchanged for twice the settle time plus a
    second, and returns the queued events, oldest first. Every warning goes in problems, which a
    test may pass in to read, and any warning that does not hold tolerate fails the test.
    """
    stop = threading.Event()
    ready = threading.Event()
    problems = [] if problems is None else problems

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
        assert [line for line in problems if not tolerate or tolerate not in line] == []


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
        assert queued[0].added == ()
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

    by_folder = {event.artist_path: event.added for event in queued}
    assert len(queued) == 3, by_folder
    assert set(by_folder) == {
        str((lib / "Artist" / "Album" / "Disc 1").resolve()),
        str((lib / "Artist" / "Album" / "Disc 2").resolve()),
        str(flat[0].resolve().parent),
    }
    assert all(added == () for added in by_folder.values())
    assert len(discs) == 4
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


def stop_the_watcher_with(tmp_path: Path, stub_lrclib: StubLrclib, signum: signal.Signals) -> None:
    """Run the real watcher, wait until it queued an album, send signum, and expect exit 0."""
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

        os.killpg(proc.pid, signum)
        assert proc.wait(timeout=30) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    stderr = proc.stderr.read().decode() if proc.stderr else ""
    assert stderr.splitlines() == [NOTICE]


def test_sigint_stops_the_watcher_with_exit_0(
    tmp_path: Path, stub_lrclib: StubLrclib, inotify_works: None
) -> None:
    stop_the_watcher_with(tmp_path, stub_lrclib, signal.SIGINT)


def test_sighup_stops_the_watcher_with_exit_0(
    tmp_path: Path, stub_lrclib: StubLrclib, inotify_works: None
) -> None:
    stop_the_watcher_with(tmp_path, stub_lrclib, signal.SIGHUP)


TRACKS = 5


def make_album_of_one(folder: Path) -> Path:
    """Copy the fixture track once into folder, and return the copy."""
    return copy_track(folder.parent, folder.name, "01 - Track.flac")


def make_album(folder: Path) -> list[Path]:
    """Copy the fixture track five times into folder, and return the copies."""
    return [copy_track(folder.parent, folder.name, f"{n:02d} - Track.flac") for n in range(1, 6)]


def age(*paths: Path, by: float = 3600.0) -> None:
    """Set the access and modification time of each path, and of everything under a folder, back."""
    old = time.time() - by
    for path in paths:
        os.utime(path, (old, old))
        for base, folders, files in os.walk(path):
            for name in (*folders, *files):
                os.utime(os.path.join(base, name), (old, old))


@dataclass(frozen=True)
class Route:
    """One way music arrives: prepare runs before the watch starts, and act returns the album."""

    name: str
    act: Callable[[Path, Path], Path]
    prepare: Callable[[Path, Path], None] = lambda lib, stage: None
    queues: int = 1


def slow_copy(lib: Path, stage: Path) -> Path:
    # About 3 s in all, with a gap between writes shorter than the settle time, so a file that is
    # still growing has to hold the queue back for the whole copy.
    folder = lib / "Slow Artist" / "2001 - Slow Copy"
    folder.mkdir(parents=True)
    for n in range(1, TRACKS + 1):
        with (folder / f"{n:02d} - Track.flac").open("wb") as handle:
            for _ in range(4):
                handle.write(os.urandom(64 * 1024))
                handle.flush()
                time.sleep(0.15)
    return folder


def move_in_album(lib: Path, stage: Path) -> Path:
    """A finished album folder renamed into an existing artist folder: one rename."""
    (lib / "Move Artist").mkdir()
    time.sleep(1)
    make_album(stage / "moved-album")
    # Old times, so only the added event of the rename can make the album count.
    age(stage / "moved-album")
    target = lib / "Move Artist" / "2002 - Moved In"
    os.rename(stage / "moved-album", target)
    return target


def copy_preserving_times(lib: Path, stage: Path) -> Path:
    """What cp -a does: an album copied into a new artist folder, with every time kept old."""
    source = stage / "copied-album"
    make_album(source)
    age(source)
    (lib / "Copy Artist").mkdir()
    target = lib / "Copy Artist" / "2008 - Copied"
    shutil.copytree(source, target, copy_function=shutil.copy2)
    return target


def move_in_artist(lib: Path, stage: Path) -> Path:
    """A whole new artist folder, album inside, renamed into the library in one step."""
    make_album(stage / "New Artist" / "2003 - Whole Artist")
    os.rename(stage / "New Artist", lib / "New Artist")
    return lib / "New Artist" / "2003 - Whole Artist"


def hardlinks(lib: Path, stage: Path) -> Path:
    """How Lidarr imports with hard links on: a new folder, then one link per track."""
    sources = make_album(stage / "linksrc")
    folder = lib / "Link Artist" / "2004 - Hardlinked"
    folder.mkdir(parents=True)
    for source in sources:
        os.link(source, folder / source.name)
    return folder


def fast_mkdir_race(lib: Path, stage: Path) -> Path:
    """A new artist, album and files created back to back, before a watch can be added below."""
    folder = lib / "Race Artist" / "2005 - Fast"
    make_album(folder)
    return folder


CONTAINER_SCRIPT = (
    "import os, pathlib, shutil, sys\n"
    "folder = pathlib.Path(sys.argv[1])\n"
    "folder.mkdir(parents=True)\n"
    "for n in range(1, 6):\n"
    "    shutil.copyfile(sys.argv[2], folder / f'{n:02d} - Track.flac')\n"
)


def container_write(lib: Path, stage: Path) -> Path:
    """Files written by another process, as a container writes through a bind mount.

    ROADMAP criterion 1, as amended, reads "having another process or container write it (an
    inotify event from a container's write is the same as any other process's)". A second
    process therefore proves the container route, with no container.
    """
    folder = lib / "Docker Artist" / "2006 - From Container"
    subprocess.run(
        [sys.executable, "-I", "-c", CONTAINER_SCRIPT, str(folder), str(FIXTURES / "t.flac")],
        check=True,
        capture_output=True,
        timeout=60,
    )
    return folder


def an_album_in_place(lib: Path, stage: Path) -> None:
    make_album(lib / "Settled Artist" / "2007 - Settled")


def retag_in_place(lib: Path, stage: Path) -> Path:
    """A tagger rewriting bytes inside each track, with the file name and size unchanged."""
    folder = lib / "Settled Artist" / "2007 - Settled"
    for track in sorted(folder.glob("*.flac")):
        fd = os.open(track, os.O_WRONLY)
        try:
            os.lseek(fd, 100, os.SEEK_SET)
            os.write(fd, b"retagged")
        finally:
            os.close(fd)
    return folder


def rename_tracks(lib: Path, stage: Path) -> Path:
    """Lidarr's Rename: every track gets a new name in the same folder."""
    folder = lib / "Settled Artist" / "2007 - Settled"
    for path in sorted(folder.glob("*.flac")):
        os.rename(path, folder / path.name.replace("Track", "Renamed"))
    return folder


def sidecar_only(lib: Path, stage: Path) -> Path:
    """plyrix writing its own lyric files must not trigger anything."""
    folder = lib / "Settled Artist" / "2007 - Settled"
    for n in range(1, TRACKS + 1):
        (folder / f"{n:02d} - Track.lrc").write_text("[00:01.00] x\n")
        (folder / f"{n:02d} - Track.txt").write_text("x\n")
    return folder


ROUTES = [
    Route("slow_copy", slow_copy),
    Route("move_in_album", move_in_album),
    Route("copy_preserving_times", copy_preserving_times),
    Route("move_in_artist", move_in_artist),
    Route("hardlinks", hardlinks),
    Route("fast_mkdir_race", fast_mkdir_race),
    Route("container_write", container_write),
    Route("retag_in_place", retag_in_place, an_album_in_place),
    Route("rename_tracks", rename_tracks, an_album_in_place),
    Route("sidecar_only", sidecar_only, an_album_in_place, queues=0),
]


@pytest.mark.parametrize("route", ROUTES, ids=lambda route: route.name)
def test_an_arrival_route_queues_one_entry(
    tmp_path: Path, inotify_works: None, route: Route
) -> None:
    lib = tmp_path / "lib"
    stage = tmp_path / "stage"
    lib.mkdir()
    stage.mkdir()
    spool_dir = tmp_path / "spool"
    route.prepare(lib, stage)
    with watch_spool(lib, spool_dir) as collect:
        folder = route.act(lib, stage)
        assert spool.entries(spool_dir) == [], "queued before the route had finished"
        queued = collect()
    assert len(queued) == route.queues, [event.artist_path for event in queued]
    if route.queues:
        assert len(list(folder.glob("*.flac"))) == TRACKS
        assert queued[0].added == ()
        assert queued[0].artist_path == str(folder.resolve())


def test_a_non_utf8_name_does_not_stop_later_albums(tmp_path: Path, inotify_works: None) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    spool_dir = tmp_path / "spool"
    problems: list[str] = []
    with watch_spool(lib, spool_dir, problems=problems, tolerate="not UTF-8") as collect:
        try:
            with open(os.path.join(os.fsencode(lib), b"bad\xff.flac"), "wb") as handle:
                handle.write(b"x")
        except OSError as error:
            message = f"this filesystem refuses a name that is not UTF-8: {error.strerror}"
            if os.environ.get("GITHUB_ACTIONS") == "true":
                pytest.fail(message)
            pytest.skip(message)
        deadline = time.monotonic() + 10
        while not problems and time.monotonic() < deadline:
            time.sleep(0.1)
        assert problems, "the watch did not report the name it could not decode"
        time.sleep(1)
        tracks = [copy_track(lib, "Later/Album", name) for name in ("01.flac", "02.flac")]
        queued = collect()
    folders = [event.artist_path for event in queued]
    assert str(tracks[0].resolve().parent) in folders


def test_chmod_r_of_a_finished_album_queues_nothing(tmp_path: Path, inotify_works: None) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    spool_dir = tmp_path / "spool"
    folder = lib / "Artist" / "Album"
    make_album(folder)
    age(lib / "Artist")
    with watch_spool(lib, spool_dir) as collect:
        for base, _dirs, files in os.walk(folder):
            os.chmod(base, 0o750)
            for name in files:
                os.chmod(os.path.join(base, name), 0o640)
        queued = collect()
    assert queued == []


def test_an_attribute_change_over_20_albums_queues_nothing(
    tmp_path: Path, inotify_works: None
) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    spool_dir = tmp_path / "spool"
    for n in range(20):
        make_album_of_one(lib / f"Artist {n:02d}" / "Album")
    age(lib)
    uid, gid = os.getuid(), os.getgid()
    with watch_spool(lib, spool_dir) as collect:
        for base, folders, files in os.walk(lib):
            for name in folders:
                path = os.path.join(base, name)
                os.chmod(path, 0o750)
                os.chown(path, uid, gid)
            for name in files:
                path = os.path.join(base, name)
                old = os.stat(path).st_mtime
                os.chmod(path, 0o640)
                os.chown(path, uid, gid)
                os.utime(path, (time.time(), old))
        assert collect() == []
        track = copy_track(lib, "New/Album", "01.flac")
        queued = collect()
    assert [event.artist_path for event in queued] == [str(track.resolve().parent)]


def test_a_chmod_over_more_than_200_album_folders_keeps_the_queue_bounded_and_the_watcher_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inotify_works: None
) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    spool_dir = tmp_path / "spool"
    for n in range(210):
        album = lib / f"Artist {n:03d}" / "Album"
        album.mkdir(parents=True)
        (album / "01.flac").write_bytes(b"")
    age(lib)
    monkeypatch.setattr(watch, "_STORM_QUIET_SECONDS", 2.0)
    problems: list[str] = []
    with watch_spool(
        lib,
        spool_dir,
        settle=0.5,
        max_wait=5.0,
        problems=problems,
        tolerate="more than 200 folders",
    ) as collect:
        for base, folders, files in os.walk(lib):
            for name in (*folders, *files):
                os.chmod(os.path.join(base, name), 0o750 if name in folders else 0o640)
        assert collect() == []
        time.sleep(4)
        assert collect() == []
        assert len([line for line in problems if "more than 200 folders" in line]) == 1
        track = copy_track(lib, "New/Album", "01.flac")
        queued = collect()
    assert [event.artist_path for event in queued] == [str(track.resolve().parent)]


def test_a_folder_that_never_goes_quiet_is_queued_after_max_wait(
    tmp_path: Path, inotify_works: None
) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    spool_dir = tmp_path / "spool"
    track = copy_track(lib, "Artist/Album", "01.flac")
    writing = threading.Event()
    finished = threading.Event()

    def keep_writing() -> None:
        writing.set()
        end = time.monotonic() + 7
        with track.open("ab") as handle:
            while time.monotonic() < end:
                handle.write(b"x")
                handle.flush()
                time.sleep(0.2)
        finished.set()

    with watch_spool(lib, spool_dir, settle=1.0, max_wait=5.0):
        writer = threading.Thread(target=keep_writing, daemon=True)
        started = time.monotonic()
        writer.start()
        assert writing.wait(5)
        while not spool.entries(spool_dir) and not finished.is_set():
            time.sleep(0.1)
        waited = time.monotonic() - started
        assert not finished.is_set(), "no entry was queued while the file was still changing"
        assert len(spool.entries(spool_dir)) == 1
        assert 4.0 <= waited < 7.0, waited
        writer.join(timeout=10)


def test_a_running_watcher_is_healthy_and_a_stopped_one_is_not(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli, inotify_works: None
) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    env = {
        "PLYRIX_MUSIC_ROOT": str(lib),
        "PLYRIX_LRCLIB_URL": stub_lrclib.base_url,
        "PLYRIX_WATCH_SETTLE": "1",
        "PLYRIX_VERBOSE": "1",
    }
    health_file = state_db_path(tmp_path).parent / "watch-health.json"
    proc = start_cli(tmp_path, ["watch"], env)
    try:
        lines = read_lines(proc)
        assert wait_for(lines, lambda: WATCHING in lines, 20), lines
        assert wait_for(lines, health_file.exists, 10), lines

        running = run_cli(["health"], env)
        assert running.returncode == 0, running.stdout
        assert running.stderr == b""
        out = running.stdout.decode().splitlines()
        assert len(out) == 1
        assert out[0].startswith("ok mode=inotify heartbeat=")
        assert str(lib) not in health_file.read_text()

        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=30) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    stopped = run_cli(["health"], env)
    assert stopped.returncode == 1
    out = stopped.stdout.decode().splitlines()
    assert len(out) == 1
    assert out[0].startswith("unhealthy")
    assert out[0].endswith("(the watcher stopped)")
    stderr = proc.stderr.read().decode() if proc.stderr else ""
    assert stderr.splitlines() == [NOTICE]


def test_an_album_copied_while_the_watcher_was_stopped_gets_lyrics_after_a_restart(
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
    health_file = state_db_path(tmp_path).parent / "watch-health.json"

    first = start_cli(tmp_path, ["watch"], env)
    try:
        first_lines = read_lines(first)
        assert wait_for(first_lines, lambda: WATCHING in first_lines, 20), first_lines
        assert wait_for(first_lines, health_file.exists, 10), first_lines
        assert len([line for line in first_lines if "plyrix run" in line]) == 1, first_lines
        first.send_signal(signal.SIGTERM)
        assert first.wait(timeout=30) == 0
    finally:
        if first.poll() is None:
            first.kill()
            first.wait()
    first_stderr = first.stderr.read().decode() if first.stderr else ""

    # The copy lands after the watcher stopped, so only the restart scan can find it.
    time.sleep(0.1)
    tracks = [copy_track(lib, "Artist/Album", name) for name in ("01.flac", "02.flac")]
    lyrics = [track.with_suffix(".lrc") for track in tracks]

    second = start_cli(tmp_path, ["watch"], env)
    try:
        lines = read_lines(second)
        assert wait_for(lines, lambda: WATCHING in lines, 20), lines
        settle = 1
        assert wait_for(lines, lambda: all(path.exists() for path in lyrics), settle + 60), lines
        assert wait_for(lines, lambda: any(line.startswith(SUMMARY) for line in lines), 30), lines
        second.send_signal(signal.SIGTERM)
        assert second.wait(timeout=30) == 0
    finally:
        if second.poll() is None:
            second.kill()
            second.wait()
    second_stderr = second.stderr.read().decode() if second.stderr else ""
    assert [line for line in lines if line.startswith("queued ")] == ["queued Artist/Album"]
    assert not any("plyrix run" in line for line in lines)
    assert first_stderr.splitlines() == [NOTICE]
    assert second_stderr.splitlines() == [NOTICE]


def test_poll_mode_is_reported_by_plyrix_health_and_an_album_still_gets_lyrics(
    tmp_path: Path, stub_lrclib: StubLrclib, run_cli: RunCli, inotify_works: None
) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    settle = 1
    env = {
        "PLYRIX_MUSIC_ROOT": str(lib),
        "PLYRIX_LRCLIB_URL": stub_lrclib.base_url,
        "PLYRIX_WATCH_SETTLE": str(settle),
        "PLYRIX_WATCH_MODE": "poll",
        "PLYRIX_WATCH_POLL_INTERVAL": "2",
        "PLYRIX_VERBOSE": "1",
    }
    health_file = state_db_path(tmp_path).parent / "watch-health.json"
    proc = start_cli(tmp_path, ["watch"], env)
    try:
        lines = read_lines(proc)
        assert wait_for(lines, lambda: WATCHING in lines, 20), lines
        assert wait_for(lines, health_file.exists, 10), lines

        running = run_cli(["health"], env)
        assert running.returncode == 0, running.stdout
        out = running.stdout.decode().splitlines()
        assert len(out) == 1
        assert out[0].startswith("ok mode=poll")

        tracks = [copy_track(lib, "Artist/Album", name) for name in ("01.flac", "02.flac")]
        lyrics = [track.with_suffix(".lrc") for track in tracks]
        assert wait_for(lines, lambda: all(path.exists() for path in lyrics), settle + 60), lines

        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=30) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    stderr = proc.stderr.read().decode() if proc.stderr else ""
    assert stderr.splitlines() == [NOTICE]


PLEX_TOKEN = "plyrix-dummy-token-0123456789"


def test_an_album_plex_has_not_scanned_yet_is_refreshed_once_plex_lists_it(
    tmp_path: Path, stub_lrclib: StubLrclib, stub_plex: StubPlex, inotify_works: None
) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    real = os.path.realpath(lib)
    stub_plex.location = real
    stub_plex.tracks = []
    env = {
        "PLYRIX_MUSIC_ROOT": str(lib),
        "PLYRIX_LRCLIB_URL": stub_lrclib.base_url,
        "PLYRIX_PLEX_URL": stub_plex.base_url,
        "PLYRIX_PLEX_SECTION": "1",
        "PLYRIX_PLEX_TOKEN": PLEX_TOKEN,
        "PLYRIX_PLEX_PACE": "0",
        "PLYRIX_WATCH_SETTLE": "1",
        "PLYRIX_VERBOSE": "1",
    }
    proc = start_cli(tmp_path, ["watch"], env)
    try:
        lines = read_lines(proc)
        assert wait_for(lines, lambda: WATCHING in lines, 20), lines

        track = copy_track(lib, "Artist/Album", "01.flac")
        assert wait_for(lines, track.with_suffix(".lrc").exists, 60), lines
        assert wait_for(lines, lambda: any(line.startswith(SUMMARY) for line in lines), 30), lines
        assert stub_plex.put_keys() == []

        # Plex has scanned the album since the drain asked.
        stub_plex.tracks = [
            plex_track("11", "10", os.fsencode(os.path.join(real, "Artist/Album/01.flac")))
        ]
        assert wait_for(lines, lambda: stub_plex.put_keys() == ["10"], 45), stub_plex.put_keys()
        time.sleep(1)
        assert stub_plex.put_keys() == ["10"]

        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=30) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    stderr = proc.stderr.read().decode() if proc.stderr else ""
    assert not any("asking Plex" in line or "busy" in line for line in stderr.splitlines())
    assert PLEX_TOKEN not in stderr
    assert not any(PLEX_TOKEN in line for line in lines)
