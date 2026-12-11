"""When a folder has stopped changing. Pure: the clock is an argument, so no os, pathlib or time."""


class Settler:
    """Per-folder quiet period. Folders are opaque keys."""

    def __init__(self, quiet: float) -> None:
        self._quiet = quiet
        self._seen: dict[bytes, tuple[float, float]] = {}

    def changed(self, folder: bytes, now: float) -> None:
        """Record that something changed in folder at now."""
        first, _ = self._seen.get(folder, (now, now))
        self._seen[folder] = (first, now)

    def due(self, now: float) -> list[bytes]:
        """Return, sorted, the folders quiet for the settle time, and forget them."""
        done = [folder for folder, (_, last) in self._seen.items() if now - last >= self._quiet]
        for folder in done:
            del self._seen[folder]
        return sorted(done)
