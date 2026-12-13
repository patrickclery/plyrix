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


class Breaker:
    """A circuit breaker for event storms: it opens when more than limit folders settle in window.

    CONTEXT [Storm]: it opens once more than limit folders have settled inside window seconds, and
    closes after quiet seconds with no events. The caller gives the clock in every call, as
    Settler's callers do. recovered returns the time the storm began, the earliest settle still in
    the window when it opened, so the caller can scan for what really changed since.
    """

    def __init__(self, limit: int = 200, window: float = 600.0, quiet: float = 60.0) -> None:
        self._limit = limit
        self._window = window
        self._quiet = quiet
        self._settles: list[tuple[float, int]] = []
        self._opened = False
        self._began = 0.0
        self._last = 0.0

    @property
    def is_open(self) -> bool:
        return self._opened

    def settled(self, count: int, now: float) -> bool:
        """Record that count folders settled at now, and return whether the breaker is open."""
        if self._opened or count <= 0:
            return self._opened
        self._settles = [(at, n) for at, n in self._settles if now - at <= self._window]
        self._settles.append((now, count))
        if sum(n for _, n in self._settles) > self._limit:
            self._opened = True
            self._began = self._settles[0][0]
            self._last = now
        return self._opened

    def activity(self, now: float) -> None:
        """Note an event at now while the breaker is open, which restarts the quiet time."""
        if self._opened:
            self._last = now

    def recovered(self, now: float) -> float | None:
        """Close an open breaker that has been quiet long enough, and return the storm's start.

        Returns None while closed, and while events are still arriving.
        """
        if not self._opened or now - self._last < self._quiet:
            return None
        self._opened = False
        self._settles = []
        return self._began
