"""When a folder has stopped changing. Pure: the clock is an argument, so no os, pathlib or time."""


class Settler:
    """Per-folder quiet period and maximum wait. Folders are opaque keys."""

    def __init__(self, quiet: float, max_wait: float) -> None:
        self._quiet = quiet
        self._max_wait = max_wait
        self._seen: dict[bytes, tuple[float, float]] = {}

    def changed(self, folder: bytes, now: float) -> None:
        """Record that something changed in folder at now."""
        first, _ = self._seen.get(folder, (now, now))
        self._seen[folder] = (first, now)

    def due(self, now: float) -> list[bytes]:
        """Return, sorted, the folders to act on, and forget them.

        A folder is due when it has been quiet for the settle time, or when it first changed
        max_wait ago, so a folder that never goes quiet is still queued.
        """
        done = [
            folder
            for folder, (first, last) in self._seen.items()
            if now - last >= self._quiet or now - first >= self._max_wait
        ]
        for folder in done:
            del self._seen[folder]
        return sorted(done)
