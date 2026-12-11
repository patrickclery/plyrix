"""Decide which folders a change touches, and list their audio. Read-only: it never writes and
never opens a file. Paths are bytes, as everywhere in plyrix."""

import os

from plyrix.domain import AUDIO_SUFFIXES


def is_audio(name: bytes) -> bool:
    """Say whether a file name is one plyrix reads, by the walker's own suffix test."""
    return os.path.splitext(name)[1].lower() in AUDIO_SUFFIXES


def classify(root: bytes, path: bytes) -> list[bytes]:
    """Return the folders that directly hold audio and that a change at path touches.

    An audio name gives its folder. A folder gives each folder under it that directly holds
    audio, since a folder renamed in raises one event for itself and none for what it holds.
    Anything else, a vanished path or a path outside root gives nothing. Symlinks are not followed.
    """
    if not _inside(root, path):
        return []
    if is_audio(path):
        return [os.path.dirname(path)]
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
                            pending.append(entry.path)
                        elif is_audio(entry.name):
                            holds_audio = True
                    except OSError:
                        continue
        except OSError:
            continue
        if holds_audio:
            found.append(directory)
    return sorted(found)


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
