"""Decide which folders a change touches, and list their audio. Read-only: it never writes and
never opens a file. Paths are bytes, as everywhere in plyrix."""

import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from plyrix import walker
from plyrix.domain import AUDIO_SUFFIXES

# NAS thumbnail folders and recycle bins hold files with audio suffixes (RESEARCH Pattern 3).
_IGNORED_NAMES = frozenset({b"@eaDir", b"#recycle"})
# Hidden system folders, by name: a blanket dot rule would also drop real albums such as
# "...And Justice for All" and ".5: The Gray Chapter", which only the daily run would then cover.
# A hidden file is still skipped whatever its suffix, which covers plyrix's own temp names.
_HIDDEN_FOLDERS = frozenset(
    {b".stfolder", b".stversions", b".AppleDouble", b".git", b".svn", b".thumbnails", b".sync"}
)
_HIDDEN_FOLDER_PREFIXES = (b".Trash",)
# CONTEXT [Grouping]: a tree with more audio folders than this is queued as one whole-folder
# entry, as an unchanged track costs a run one stat, and a listing of each folder would not.
_TREE_CAP = 200
# A scan checks the stop flag and reports progress this often, so SIGTERM stays prompt and the
# heartbeat keeps beating while it walks a long tree (RESEARCH Pitfall 4).
_SCAN_STEP = 200


@dataclass(frozen=True)
class Arrival:
    """A folder to queue. A tree is run whole, with no track list."""

    folder: bytes
    tree: bool


@dataclass(frozen=True)
class Scan:
    """The folders a folder-time scan found, sorted, and whether it walked the whole tree.

    mtimes holds each found folder's mtime, in the same order; a scan made by hand may leave it
    empty.
    """

    folders: tuple[bytes, ...]
    complete: bool
    mtimes: tuple[float, ...] = ()


def is_audio(name: bytes) -> bool:
    """Say whether a file name is one plyrix reads, by the walker's own suffix test."""
    return os.path.splitext(name)[1].lower() in AUDIO_SUFFIXES


def classify(root: bytes, path: bytes, excludes: Sequence[str] = ()) -> list[Arrival]:
    """Return the folders that directly hold audio and that a change at path touches.

    An audio name gives its folder. A folder gives each folder under it that directly holds
    audio, since a folder renamed in raises one event for itself and none for what it holds, or
    one tree arrival when there are more than the cap. A path under a hidden system or NAS folder,
    a hidden file, a path an exclude pattern matches, a vanished path and a path outside root give
    nothing. Symlinks are not followed.
    """
    if not _inside(root, path) or _ignored(root, path, excludes, is_file=is_audio(path)):
        return []
    if is_audio(path):
        return [Arrival(os.path.dirname(path), False)]
    if os.path.islink(path) or not os.path.isdir(path):
        return []
    found: list[bytes] = []
    pending = [path]
    while pending:
        directory = pending.pop()
        holds_audio = False
        try:
            with os.scandir(directory) as listing:
                for entry in listing:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if not _ignored(root, entry.path, excludes, is_file=False):
                                pending.append(entry.path)
                        elif is_audio(entry.name) and not walker.is_excluded(
                            root, entry.path, excludes
                        ):
                            holds_audio = True
                    except OSError:
                        continue
        except OSError:
            continue
        if holds_audio:
            found.append(directory)
            if len(found) > _TREE_CAP:
                return [Arrival(path, True)]
    return [Arrival(folder, False) for folder in sorted(found)]


def holds_audio(root: bytes, folder: bytes, excludes: Sequence[str] = ()) -> bool:
    """Say whether folder directly holds a plain audio file that no exclude pattern matches."""
    try:
        with os.scandir(folder) as listing:
            return any(
                is_audio(entry.name)
                and _is_plain_file(entry)
                and not walker.is_excluded(root, entry.path, excludes)
                for entry in listing
            )
    except OSError:
        return False


def changed_dirs(
    root: bytes,
    since: float,
    excludes: Sequence[str] = (),
    *,
    stop: Callable[[], bool] | None = None,
    progress: Callable[[], None] | None = None,
) -> Scan:
    """Return the folders under root that directly hold audio and changed at or after since.

    A folder changed when its mtime is at or after since, or when it was moved in: its ctime is at
    or after since and so is its parent's mtime, and every folder under a moved-in folder counts
    too. A copy that keeps old times into an existing artist folder is found this way, and a bulk
    chmod, which moves ctime alone, is not. Tracks copied with their old times into an album
    folder that already existed move no folder time and are left to the daily run.

    Only folders are stat-ed and listed, never followed through a symlink, and nothing is
    written. Every _SCAN_STEP folders it calls progress and stops, incomplete, when stop says so.
    A folder that can't be listed is skipped, as the walker skips it.
    """
    try:
        top = os.lstat(root)
    except OSError:
        return Scan((), False)
    if stop is not None and stop():
        return Scan((), False)
    found: list[tuple[bytes, float]] = []
    visited = 0
    # (folder, its mtime, whether it or a folder above it was moved in)
    pending = [(root, top.st_mtime, False)]
    while pending:
        directory, mtime, moved_in = pending.pop()
        visited += 1
        if visited % _SCAN_STEP == 0:
            if progress is not None:
                progress()
            if stop is not None and stop():
                return _scan(found, complete=False)
        changed = moved_in or mtime >= since
        holds = False
        try:
            with os.scandir(directory) as listing:
                for entry in listing:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if _ignored(root, entry.path, excludes, is_file=False):
                                continue
                            info = entry.stat(follow_symlinks=False)
                            moved = moved_in or (info.st_ctime >= since and mtime >= since)
                            pending.append((entry.path, info.st_mtime, moved))
                        elif (
                            changed
                            and not holds
                            and is_audio(entry.name)
                            and entry.is_file(follow_symlinks=False)
                            and not walker.is_excluded(root, entry.path, excludes)
                        ):
                            holds = True
                    except OSError:
                        continue
        except OSError:
            continue
        if changed and holds:
            found.append((directory, mtime))
    return _scan(found, complete=True)


def _scan(found: list[tuple[bytes, float]], *, complete: bool) -> Scan:
    ordered = sorted(found)
    return Scan(
        tuple(folder for folder, _ in ordered), complete, tuple(mtime for _, mtime in ordered)
    )


def capped(root: bytes, folders: Sequence[bytes]) -> list[Arrival]:
    """Return one arrival per folder, or one tree arrival for root past the cap."""
    if len(folders) > _TREE_CAP:
        return [Arrival(root, True)]
    return [Arrival(folder, False) for folder in folders]


def _is_plain_file(entry: "os.DirEntry[bytes]") -> bool:
    try:
        return entry.is_file(follow_symlinks=False)
    except OSError:
        return False


def _inside(root: bytes, path: bytes) -> bool:
    prefix = root.rstrip(b"/") + b"/"
    return path.startswith(prefix)


def _ignored(root: bytes, path: bytes, excludes: Sequence[str], *, is_file: bool) -> bool:
    parts = path[len(root.rstrip(b"/")) + 1 :].split(b"/")
    name = parts.pop() if is_file else b""
    if name.startswith(b"."):
        return True
    for part in parts:
        if part in _IGNORED_NAMES or part in _HIDDEN_FOLDERS:
            return True
        if part.startswith(_HIDDEN_FOLDER_PREFIXES):
            return True
    return walker.is_excluded(root, path, excludes)
