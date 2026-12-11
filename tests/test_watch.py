"""The watcher core with fake events and a fake clock: no inotify, no child, no guard."""

import os
import shutil
import threading
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

import pytest
import watchfiles

from conftest import copy_track
from plyrix import lidarr, spool, watch

Batch = list[bytes]


def lib_of(tmp_path: Path) -> Path:
    lib = tmp_path / "lib"
    lib.mkdir(exist_ok=True)
    return lib


def options(tmp_path: Path, settle: float = 10, max_wait: float = 600) -> watch.Options:
    return watch.Options(
        root=os.fsencode(lib_of(tmp_path)),
        spool_dir=tmp_path / "spool",
        settle=settle,
        max_wait=max_wait,
        verbose=False,
    )


class Recorder:
    def __init__(self) -> None:
        self.ticks: list[float] = []
        self.shut = 0

    def tick(self, now: float) -> None:
        self.ticks.append(now)

    def shutdown(self) -> None:
        self.shut += 1


def drive(
    opts: watch.Options,
    events: Iterable[Batch],
    *,
    stop: threading.Event | None = None,
    ticker: watch.Ticker | None = None,
    step: float = 1.0,
) -> tuple[list[str], list[str]]:
    """Run the loop over events with a clock that moves step per batch; return (said, warned)."""
    moments = iter(float(n) * step for n in range(100_000))
    said: list[str] = []
    warned: list[str] = []
    watch.run(
        opts,
        events=events,
        clock=lambda: next(moments),
        stop=stop or threading.Event(),
        say=said.append,
        warn=warned.append,
        ticker=ticker,
    )
    return said, warned


def queued(opts: watch.Options) -> list[lidarr.Event]:
    found = [lidarr.parse(spool.read(path)) for path in spool.entries(opts.spool_dir)]
    return [event for event in found if event is not None]


def b(path: Path) -> bytes:
    return os.fsencode(path)


def quiet(n: int = 12) -> list[Batch]:
    return [[] for _ in range(n)]


def test_an_audio_change_then_quiet_queues_one_entry_with_its_tracks(tmp_path: Path) -> None:
    lib = lib_of(tmp_path)
    tracks = [copy_track(lib, "A/B", name) for name in ("1.flac", "2.flac")]
    opts = options(tmp_path)
    drive(opts, [[b(tracks[0])], *quiet()])
    events = queued(opts)
    assert len(events) == 1
    assert events[0].type == lidarr.ALBUM_DOWNLOAD
    assert list(events[0].added) == [str(track) for track in tracks]
    assert events[0].artist_path == str(lib / "A" / "B")


def test_nothing_is_queued_before_the_quiet_time(tmp_path: Path) -> None:
    track = copy_track(lib_of(tmp_path), "A/B", "1.flac")
    opts = options(tmp_path)
    drive(opts, [[b(track)], *quiet(9)])
    assert queued(opts) == []


def test_non_audio_changes_queue_nothing(tmp_path: Path) -> None:
    lib = lib_of(tmp_path)
    track = copy_track(lib, "A/B", "1.flac")
    others = [
        track.with_suffix(".lrc"),
        track.parent / ".plyrix-0123abcd.part",
        track.parent / "cover.jpg",
    ]
    for other in others:
        other.write_bytes(b"x")
    opts = options(tmp_path)
    drive(opts, [[b(other) for other in others], *quiet()])
    assert queued(opts) == []


def test_a_folder_event_queues_each_subfolder_holding_audio(tmp_path: Path) -> None:
    lib = lib_of(tmp_path)
    copy_track(lib, "Artist/One", "1.flac")
    copy_track(lib, "Artist/Two", "1.flac")
    (lib / "Artist" / "Scans").mkdir()
    (lib / "Artist" / "Scans" / "cover.jpg").write_bytes(b"x")
    opts = options(tmp_path)
    drive(opts, [[b(lib / "Artist")], *quiet()])
    assert sorted(event.artist_path for event in queued(opts)) == [
        str(lib / "Artist" / "One"),
        str(lib / "Artist" / "Two"),
    ]


def test_a_changed_track_queues_its_folder_again(tmp_path: Path) -> None:
    track = copy_track(lib_of(tmp_path), "A/B", "1.flac")
    opts = options(tmp_path)
    drive(opts, [[b(track)], *quiet(), [b(track)], *quiet()])
    assert len(queued(opts)) == 2


def test_a_vanished_folder_queues_nothing(tmp_path: Path) -> None:
    lib = lib_of(tmp_path)
    track = copy_track(lib, "A/B", "1.flac")
    opts = options(tmp_path)
    events: list[Batch] = [[b(track)]]

    def gone() -> Iterator[Batch]:
        yield from events
        shutil.rmtree(lib / "A")
        yield from quiet()

    drive(opts, gone())
    assert queued(opts) == []


def test_a_path_outside_the_root_queues_nothing(tmp_path: Path) -> None:
    elsewhere = copy_track(tmp_path / "other", "A", "1.flac")
    opts = options(tmp_path)
    drive(opts, [[b(elsewhere)], *quiet()])
    assert queued(opts) == []


def test_stop_ends_the_loop_and_shuts_the_ticker_down(tmp_path: Path) -> None:
    stop = threading.Event()
    ticker = Recorder()
    seen = 0

    def events() -> Iterator[Batch]:
        nonlocal seen
        for n in range(1000):
            seen += 1
            if n == 3:
                stop.set()
            yield []

    drive(options(tmp_path), events(), stop=stop, ticker=ticker)
    assert seen == 4
    assert len(ticker.ticks) == 4
    assert ticker.shut == 1


def test_the_ticker_is_shut_down_when_the_events_fail(tmp_path: Path) -> None:
    ticker = Recorder()

    def events() -> Iterator[Batch]:
        yield []
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        drive(options(tmp_path), events(), ticker=ticker)
    assert ticker.shut == 1


def test_a_spool_write_failure_warns_and_the_loop_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = lib_of(tmp_path)
    first = copy_track(lib, "A/One", "1.flac")
    second = copy_track(lib, "A/Two", "1.flac")
    opts = options(tmp_path)
    real_put = spool.put
    calls = 0

    def put(directory: Path, fields: dict[str, str]) -> Path:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise spool.SpoolError("no")
        if calls == 2:
            raise OSError("full")
        return real_put(directory, fields)

    monkeypatch.setattr(spool, "put", put)
    third = copy_track(lib, "A/Three", "1.flac")
    _, warned = drive(opts, [[b(first), b(second), b(third)], *quiet()])
    assert len(warned) == 2
    assert all("lidarr_spool (PLYRIX_LIDARR_SPOOL)" in line for line in warned)
    assert all(str(lib) not in line and "flac" not in line for line in warned)
    # The folders are queued in sorted order, so the third one is the one that gets through.
    assert [event.artist_path for event in queued(opts)] == [str(lib / "A" / "Two")]


def test_verbose_says_it_is_watching_once_and_what_it_queued(tmp_path: Path) -> None:
    lib = lib_of(tmp_path)
    track = copy_track(lib, "A/B", "1.flac")
    opts = watch.Options(
        root=b(lib), spool_dir=tmp_path / "spool", settle=10, max_wait=600, verbose=True
    )
    said, _ = drive(opts, [[b(track)], *quiet()])
    assert said == ["plyrix: watching music_root (PLYRIX_MUSIC_ROOT)", "queued A/B"]


class Fake:
    """A stand-in for watchfiles.watch: each call plays the next script, then stops the loop."""

    def __init__(
        self, stop: threading.Event, *scripts: Callable[[], Iterator[set[tuple[object, str]]]]
    ):
        self.stop = stop
        self.scripts = list(scripts)
        self.calls = 0

    def __call__(self, root: str, **kwargs: object) -> Iterator[set[tuple[object, str]]]:
        assert kwargs["watch_filter"] is None
        self.calls += 1
        if not self.scripts:
            self.stop.set()
            return iter(())
        return self.scripts.pop(0)()


class Moving:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_a_non_utf8_name_restarts_the_watch_with_one_warning(tmp_path: Path) -> None:
    stop = threading.Event()
    clock = Moving()
    warned: list[str] = []
    root = b(lib_of(tmp_path))

    def bad() -> Iterator[set[tuple[object, str]]]:
        yield {(watchfiles.Change.added, os.fsdecode(root) + "/a.flac")}
        raise RuntimeError("Unable to decode path")

    def later() -> Iterator[set[tuple[object, str]]]:
        clock.now = 10
        raise RuntimeError("Unable to decode path")
        yield set()

    def much_later() -> Iterator[set[tuple[object, str]]]:
        clock.now = 100
        raise RuntimeError("Unable to decode path")
        yield set()

    fake = Fake(stop, bad, later, much_later)
    batches = list(watch.inotify_batches(root, stop, warned.append, watch_fn=fake, clock=clock))
    assert batches == [[root + b"/a.flac"]]
    assert fake.calls == 4
    assert len(warned) == 2
    assert all("UTF-8" in line for line in warned)
    assert all(os.fsdecode(root) not in line and "a.flac" not in line for line in warned)


class WaitingStop(threading.Event):
    """An event whose wait never sleeps, and which brings a folder back on its second wait."""

    def __init__(self, bring_back: Path) -> None:
        super().__init__()
        self.bring_back = bring_back
        self.timeouts: list[float | None] = []

    def wait(self, timeout: float | None = None) -> bool:
        self.timeouts.append(timeout)
        if len(self.timeouts) == 2:
            self.bring_back.mkdir()
        return self.is_set()


def test_a_deleted_root_waits_and_restarts_the_watch(tmp_path: Path) -> None:
    root = lib_of(tmp_path)
    stop = WaitingStop(root)
    warned: list[str] = []

    def dies() -> Iterator[set[tuple[object, str]]]:
        shutil.rmtree(root)
        yield {(watchfiles.Change.deleted, str(root))}
        raise AssertionError("the watch was not given up on")

    def back() -> Iterator[set[tuple[object, str]]]:
        yield set()

    fake = Fake(stop, dies, back)
    batches = list(watch.inotify_batches(b(root), stop, warned.append, watch_fn=fake))
    assert batches == [[b(root)], []]
    assert fake.calls == 3
    assert len(stop.timeouts) == 2
    assert set(stop.timeouts) == {2.0}
    assert len(warned) == 1
    assert "music_root (PLYRIX_MUSIC_ROOT)" in warned[0]
    assert str(root) not in warned[0]


def test_a_missing_root_at_start_waits_too(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    stop = WaitingStop(root)
    warned: list[str] = []

    def missing() -> Iterator[set[tuple[object, str]]]:
        raise FileNotFoundError("No path was found.")
        yield set()

    def back() -> Iterator[set[tuple[object, str]]]:
        yield set()

    fake = Fake(stop, missing, back)
    batches = list(watch.inotify_batches(b(root), stop, warned.append, watch_fn=fake))
    assert batches == [[]]
    assert root.is_dir()
    assert len(warned) == 1
    assert "music_root (PLYRIX_MUSIC_ROOT)" in warned[0]
    assert str(root) not in warned[0]
