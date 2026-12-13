"""Decide which folders a change touches, and list their audio. Read-only: it never writes and
never opens a file. Paths are bytes, as everywhere in plyrix."""

import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from plyrix import walker
from plyrix.domain import AUDIO_SUFFIXES, Kind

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


@dataclass(frozen=True)
class Listing:
    """What a folder held at one moment: its visible names and how new its newest audio is."""

    names: frozenset[bytes]
    # The newest st_ctime among its plain audio files, 0.0 with none.
    audio_ctime: float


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


def changed_since(root: bytes, folder: bytes, since: float, excludes: Sequence[str] = ()) -> bool:
    """Say whether folder, or a plain audio file directly in it, has an mtime at or after since.

    A hidden audio name and one an exclude pattern matches do not count, as the walker skips them.
    A folder that can't be read counts as changed, so the caller's own checks decide. Nothing is
    followed through a symlink, and nothing is written.
    """
    try:
        if os.lstat(folder).st_mtime >= since:
            return True
        with os.scandir(folder) as listing:
            for entry in listing:
                try:
                    if (
                        is_audio(entry.name)
                        and not entry.name.startswith(b".")
                        and _is_plain_file(entry)
                        and not walker.is_excluded(root, entry.path, excludes)
                        and entry.stat(follow_symlinks=False).st_mtime >= since
                    ):
                        return True
                except OSError:
                    continue
    except OSError:
        return True
    return False


def listing(folder: bytes) -> Listing | None:
    """List folder once, or return None when it can't be listed.

    A hidden file is left out, which also leaves out plyrix's temp names; a hidden folder is kept,
    as an album can be named "...And Justice for All". Audio files are stat-ed without following
    a symlink. Nothing is written.
    """
    names: set[bytes] = set()
    newest = 0.0
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                try:
                    is_folder = entry.is_dir(follow_symlinks=False)
                    if entry.name.startswith(b".") and not is_folder:
                        continue
                    names.add(entry.name)
                    if is_audio(entry.name) and entry.is_file(follow_symlinks=False):
                        newest = max(newest, entry.stat(follow_symlinks=False).st_ctime)
                except OSError:
                    continue
    except OSError:
        return None
    return Listing(frozenset(names), newest)


def only_sidecars_added(before: Listing, now: Listing) -> bool:
    """Say whether the only change from before to now is `.lrc` or `.txt` files for audio there.

    That is what plyrix's own drain does to a folder it has just run. It is true only when no name
    is gone, at least one is new, every new name is a sidecar suffix plyrix writes on the stem of
    an audio file now in the folder, and no audio file changed (its ctime moves on an in-place
    tag edit or a rename over it). Any other change is false, so the rule errs toward queuing.
    """
    if not before.names <= now.names:
        return False
    added = now.names - before.names
    if not added or now.audio_ctime > before.audio_ctime:
        return False
    stems = {os.path.splitext(name)[0] for name in now.names if is_audio(name)}
    suffixes = {kind.value for kind in Kind}
    return all(
        (parts := os.path.splitext(name))[1] in suffixes and parts[0] in stems for name in added
    )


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
