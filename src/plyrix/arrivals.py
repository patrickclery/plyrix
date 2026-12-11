"""Decide which folders a change touches, and list their audio. Read-only: it never writes and
never opens a file. Paths are bytes, as everywhere in plyrix."""

import os
from collections.abc import Sequence
from dataclasses import dataclass

from plyrix import walker
from plyrix.domain import AUDIO_SUFFIXES

# NAS thumbnail folders and recycle bins hold files with audio suffixes (RESEARCH Pattern 3).
_IGNORED_NAMES = frozenset({b"@eaDir", b"#recycle"})
# Hidden system folders, by name: a blanket dot rule would also drop real albums such as
# "...And Justice for All" and ".5: The Gray Chapter", which only the weekly run would then cover.
# A hidden file is still skipped whatever its suffix, which covers plyrix's own temp names.
_HIDDEN_FOLDERS = frozenset(
    {b".stfolder", b".stversions", b".AppleDouble", b".git", b".svn", b".thumbnails", b".sync"}
)
_HIDDEN_FOLDER_PREFIXES = (b".Trash",)
# CONTEXT [Grouping]: a tree with more audio folders than this is queued as one whole-folder
# entry, as an unchanged track costs a run one stat, and a listing of each folder would not.
_TREE_CAP = 200


@dataclass(frozen=True)
class Arrival:
    """A folder to queue. A tree is run whole, with no track list."""

    folder: bytes
    tree: bool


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
                        elif is_audio(entry.name):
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


def holds_audio(folder: bytes) -> bool:
    """Say whether folder directly holds a plain audio file."""
    try:
        with os.scandir(folder) as listing:
            return any(is_audio(entry.name) and _is_plain_file(entry) for entry in listing)
    except OSError:
        return False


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
