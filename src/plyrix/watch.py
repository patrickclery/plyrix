"""The arrival watcher: it queues folders of new audio once they settle.

It hears changes under music_root, waits until a folder has been quiet for the settle time, and
puts one Lidarr-shaped event in the spool, which a drain turns into lyric files. It never writes in
the library and never opens the state database. It is the only module that imports watchfiles. The
child process that runs the drain is not here yet.
"""

import os
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import watchfiles

from plyrix import arrivals, lidarr, settle, spool

# A tick at least this often, in milliseconds, so the settle rule is checked on a quiet tree.
_TICK_MS = 500
# A grouping window, in milliseconds; watchfiles' own default of 1600 is far too slow.
_DEBOUNCE_MS = 200
_STEP_MS = 50
# A watch that failed on an undecodable name restarts at once, and says so at most this often.
_RESTART_NOTICE_SECONDS = 60.0
# How long to wait between looks for a music_root that has gone.
_ROOT_POLL_SECONDS = 2.0


@dataclass(frozen=True)
class Options:
    """What the loop needs: the real path of music_root, where to queue, and the timing."""

    root: bytes
    spool_dir: Path
    settle: float
    max_wait: float
    verbose: bool


class Ticker(Protocol):
    """Work that runs once per batch, after queueing, and when the loop ends."""

    def tick(self, now: float) -> None: ...

    def shutdown(self) -> None: ...


def inotify_batches(
    root: bytes,
    stop: threading.Event,
    warn: Callable[[str], None],
    *,
    watch_fn: Callable[..., Iterable[Iterable[tuple[object, str]]]] = watchfiles.watch,
    clock: Callable[[], float] = time.monotonic,
) -> Iterator[list[bytes]]:
    """Yield each batch of changed paths under root, sorted, and an empty list on a quiet tick.

    watch_filter is None because the default one drops events under folders such as .git, and
    plyrix's own allow-list is the only filter. The watch is started again when it dies: for a
    file name that is not UTF-8, which watchfiles raises as a plain RuntimeError, and for a root
    that was deleted or is not there yet. A message names a setting, never a file.
    """
    last_notice: float | None = None
    while not stop.is_set():
        try:
            for changes in watch_fn(
                os.fsdecode(root),
                watch_filter=None,
                debounce=_DEBOUNCE_MS,
                step=_STEP_MS,
                rust_timeout=_TICK_MS,
                yield_on_timeout=True,
                stop_event=stop,
            ):
                batch = [(kind, os.fsencode(path)) for kind, path in changes]
                yield sorted(path for _, path in batch)
                if any(_root_deleted(root, kind, path) for kind, path in batch):
                    # The watch of a deleted root stays silent for good, even once it is back.
                    _wait_for_root(root, stop, warn)
                    break
        except RuntimeError:
            now = clock()
            if last_notice is None or now - last_notice >= _RESTART_NOTICE_SECONDS:
                last_notice = now
                warn(
                    "plyrix: a file name that is not UTF-8 stopped the watch for a moment; "
                    "restarting, and the next weekly run will cover anything missed"
                )
        except FileNotFoundError:
            _wait_for_root(root, stop, warn)


def _root_deleted(root: bytes, kind: object, path: bytes) -> bool:
    return kind == watchfiles.Change.deleted and path.rstrip(b"/") == root.rstrip(b"/")


def _wait_for_root(root: bytes, stop: threading.Event, warn: Callable[[str], None]) -> None:
    warn("plyrix: music_root (PLYRIX_MUSIC_ROOT) is gone; waiting for it to come back")
    while not stop.is_set() and not os.path.isdir(root):
        stop.wait(_ROOT_POLL_SECONDS)


def run(
    options: Options,
    *,
    events: Iterable[list[bytes]],
    clock: Callable[[], float],
    stop: threading.Event,
    say: Callable[[str], None],
    warn: Callable[[str], None],
    ticker: Ticker | None = None,
) -> None:
    """Queue each folder that has had no change for the settle time, until stop is set."""
    settler = settle.Settler(options.settle, options.max_wait)
    announced = False
    try:
        for batch in events:
            now = clock()
            if options.verbose and not announced:
                announced = True
                say("plyrix: watching music_root (PLYRIX_MUSIC_ROOT)")
            for path in batch:
                for folder in arrivals.classify(options.root, path):
                    settler.changed(folder, now)
            for folder in settler.due(now):
                try:
                    _queue(options, folder, say)
                except (spool.SpoolError, OSError):
                    warn(
                        "plyrix: lidarr_spool (PLYRIX_LIDARR_SPOOL) can't be written, so an "
                        "album was not queued; the next weekly run will cover it"
                    )
            if ticker is not None:
                ticker.tick(now)
            if stop.is_set():
                break
    finally:
        if ticker is not None:
            ticker.shutdown()


def _queue(options: Options, folder: bytes, say: Callable[[str], None]) -> None:
    tracks = arrivals.audio_in(folder)
    if not tracks:
        return
    event = lidarr.arrival_event(os.fsdecode(folder), [os.fsdecode(track) for track in tracks])
    spool.put(options.spool_dir, event)
    if options.verbose:
        say(f"queued {os.fsdecode(os.path.relpath(folder, options.root))}")
