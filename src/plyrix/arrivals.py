"""Decide which folders a change touches, and list their audio. Read-only: it never writes and
never opens a file. Paths are bytes, as everywhere in plyrix."""

import os
from collections.abc import Sequence
from dataclasses import dataclass

from plyrix import walker
from plyrix.domain import AUDIO_SUFFIXES

# NAS thumbnail folders and recycle bins hold files with audio suffixes (RESEARCH Pattern 3).
# A name that starts with a dot is skipped too, which covers plyrix's own temp names and every
# hidden folder.
_IGNORED_NAMES = frozenset({b"@eaDir", b"#recycle"})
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
    one tree arrival when there are more than the cap. A path under a hidden or NAS folder, or
    one an exclude pattern matches, a vanished path or a path outside root gives nothing.
    Symlinks are not followed.
    """
    if not _inside(root, path) or _ignored(root, path, excludes):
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
                            if not _ignored(root, entry.path, excludes):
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


def audio_in(folder: bytes) -> list[bytes]:
    """Return the sorted full paths of the audio files directly in folder."""
    try:
        with os.scandir(folder) as listing:
            return sorted(
                entry.path for entry in listing if is_audio(entry.name) and _is_plain_file(entry)
            )
    except OSError:
        return []


def _is_plain_file(entry: "os.DirEntry[bytes]") -> bool:
    try:
        return entry.is_file(follow_symlinks=False)
    except OSError:
        return False


def _inside(root: bytes, path: bytes) -> bool:
    prefix = root.rstrip(b"/") + b"/"
    return path.startswith(prefix)


def _ignored(root: bytes, path: bytes, excludes: Sequence[str]) -> bool:
    relative = path[len(root.rstrip(b"/")) + 1 :]
    for part in relative.split(b"/"):
        if part.startswith(b".") or part in _IGNORED_NAMES:
            return True
    return walker.is_excluded(root, path, excludes)
