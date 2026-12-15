"""Server gate: throwaway Jellyfin and Navidrome read the sidecars plyrix writes.

Skipped unless PLYRIX_SERVER_GATE names a scratch folder, and never run in hosted CI. The two
server images are pinned by digest, and are pulled only when PLYRIX_SERVER_GATE_PULL=1 and the
pinned digest is missing from the local images, so a run never downloads gigabytes by surprise.

Each server runs in a container of its own name on a loopback port, as the uid and gid of the user
running the gate, with mounts only from a fresh run folder inside the scratch folder and the music
library read-only. The library is built by the real `plyrix run` against a stub LRCLIB, so the
sidecars are the ones plyrix writes. The gate then asks each server's own API whether the lyrics
show, and for a sidecar written after the first scan, which action made the server show it.

Teardown removes both containers and the run folder, and checks that every audio file is
byte-identical and that every other container and image is unchanged.

Its output and its result file hold server versions, image digests, the date, variant names,
booleans, actions and seconds, and no path, title or lyric text.
"""

import datetime
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from conftest import CANARY, FIXTURES, RECORD, RunCli, StubLrclib
from plyrix.domain import AUDIO_SUFFIXES

NAVIDROME_IMAGE = (
    "deluan/navidrome@sha256:9e53a54af883627d7c4ca54a7a11c804e4b89844544eb715656fa93badce0ce4"
)
JELLYFIN_IMAGE = (
    "jellyfin/jellyfin@sha256:fea863d0cd9ec445985d9c75fc6ed64e38a1d2766cf0c250a33d553f4fc1b771"
)
NAVIDROME_NAME = "plyrix-gate-navidrome"
JELLYFIN_NAME = "plyrix-gate-jellyfin"
NAVIDROME_PORT = 14533
JELLYFIN_PORT = 18096
GENERATED_NAME = re.compile(r"^[a-z]+_[a-z]+$")
START_TIMEOUT = 180
SCAN_TIMEOUT = 180
SHOW_TIMEOUT = 60
KICK_AFTER = 45
POLL_SECONDS = 2

pytestmark = [
    pytest.mark.server_compat,
    pytest.mark.skipif(
        not os.environ.get("PLYRIX_SERVER_GATE"),
        reason="set PLYRIX_SERVER_GATE to a scratch folder for the throwaway servers",
    ),
]

_AUDIO = {suffix.decode() for suffix in AUDIO_SUFFIXES}
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# One album folder per case: A has a synced sidecar, P a plain one, L gets its sidecar later.
# Each holds a different audio type, because Navidrome reports a path built from tags, not the
# file's own, so a song is told apart by its suffix.
ALBUMS = (("A", "t.flac"), ("P", "t.mp3"), ("L", "t.ogg"))
BY_SUFFIX = {Path(name).suffix.lstrip("."): album for album, name in ALBUMS}
PLAIN_RECORD = {key: value for key, value in RECORD.items() if key != "syncedLyrics"}


def docker(*args: str, timeout: int = 600) -> subprocess.CompletedProcess[str]:
    if shutil.which("docker") is None:
        pytest.fail("PLYRIX_SERVER_GATE is set but docker is not on PATH")
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=False, timeout=timeout
    )


def containers() -> dict[str, tuple[str, str]]:
    """Return each container's name, with its ID and state."""
    proc = docker("ps", "-a", "--no-trunc", "--format", "{{.Names}}\t{{.ID}}\t{{.State}}")
    assert proc.returncode == 0, "docker ps failed"
    listed = {}
    for line in proc.stdout.splitlines():
        name, ident, state = line.split("\t")
        listed[name] = (ident, state)
    return listed


def images() -> list[str]:
    proc = docker("images", "--no-trunc", "--format", "{{.Repository}}:{{.Tag}} {{.ID}}")
    assert proc.returncode == 0, "docker images failed"
    return sorted(proc.stdout.splitlines())


def ensure_image(reference: str) -> None:
    """Fail unless the pinned image is local, pulling it only when PLYRIX_SERVER_GATE_PULL=1."""
    if docker("image", "inspect", "--format", "{{.Id}}", reference).returncode == 0:
        return
    if os.environ.get("PLYRIX_SERVER_GATE_PULL") != "1":
        pytest.fail("a pinned server image is missing: set PLYRIX_SERVER_GATE_PULL=1 to pull it")
    assert docker("pull", reference, timeout=3600).returncode == 0, "docker pull failed"


def call(
    method: str,
    url: str,
    body: object = None,
    headers: dict[str, str] | None = None,
    timeout: int = 60,
) -> tuple[int, Any]:
    """Send one request to a loopback server, and return its status and JSON body or None."""
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    for name, value in (headers or {}).items():
        request.add_header(name, value)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            raw, status = response.read(), response.status
    except urllib.error.HTTPError as error:
        raw, status = error.read(), error.code
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, None


def poll(check: Callable[[], bool], timeout: float) -> int | None:
    """Return the whole seconds until check holds, or None if it never does within timeout."""
    start = time.monotonic()
    while True:
        try:
            if check():
                return int(time.monotonic() - start)
        except OSError:
            pass
        if time.monotonic() - start >= timeout:
            return None
        time.sleep(POLL_SECONDS)


def audio_hashes(folder: Path) -> dict[str, str]:
    """Return each audio file's sha256, by its path relative to folder."""
    hashes = {}
    for path in sorted(folder.rglob("*")):
        if path.is_file() and path.suffix.lower() in _AUDIO:
            hashes[str(path.relative_to(folder))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


@dataclass
class Run:
    """One test's run folder, its music library and the audio hashes taken when it was built."""

    folder: Path
    music: Path
    baseline: dict[str, str] = field(default_factory=dict)


@pytest.fixture(scope="session")
def result() -> Iterator[dict[str, Any]]:
    """The result every test adds to, written once at the end of the session."""
    record: dict[str, Any] = {"date": datetime.date.today().isoformat(), "variants": []}
    yield record
    text = json.dumps(record, indent=2) + "\n"
    assert CANARY not in text, "the result holds lyric text"
    assert "/run-" not in text, "the result holds a run folder path"
    destination = os.environ.get("PLYRIX_GATE_RESULT")
    if destination:
        Path(destination).write_text(text, encoding="utf-8")


def remove_run_folder(folder: Path) -> None:
    try:
        shutil.rmtree(folder)
    except OSError:
        # Something a container's user owns, removed with the pinned image, never pulled.
        docker(
            "run", "--rm", "--pull", "never", "--entrypoint", "sh",
            "-v", f"{folder}:/run-folder", NAVIDROME_IMAGE,
            "-c", "rm -rf /run-folder/* /run-folder/.[!.]*",
        )  # fmt: skip
        shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture
def run_folder(result: dict[str, Any]) -> Iterator[Run]:
    """A fresh run folder, with teardown that always runs and whose findings are asserted."""
    scratch = Path(os.environ["PLYRIX_SERVER_GATE"]).resolve()
    if not scratch.is_dir():
        pytest.fail("PLYRIX_SERVER_GATE is not a folder")
    for reference in (NAVIDROME_IMAGE, JELLYFIN_IMAGE):
        ensure_image(reference)
    before_containers = containers()
    before_images = images()
    for name in (NAVIDROME_NAME, JELLYFIN_NAME):
        if name in before_containers:
            pytest.fail(f"a container named {name} already exists")
    folder = Path(tempfile.mkdtemp(prefix="run-", dir=scratch))
    run = Run(folder, folder / "music")
    try:
        yield run
    finally:
        docker("rm", "-f", NAVIDROME_NAME, JELLYFIN_NAME)
        unchanged = audio_hashes(run.music) == run.baseline if run.baseline else False
        remove_run_folder(folder)
        after_containers = containers()
        named = {
            name: entry
            for name, entry in before_containers.items()
            if not GENERATED_NAME.fullmatch(name)
        }
        checks = {
            "audio_unchanged": unchanged,
            "named_containers_unchanged": all(
                after_containers.get(name) == entry for name, entry in named.items()
            ),
            "gate_containers_gone": not {NAVIDROME_NAME, JELLYFIN_NAME} & set(after_containers),
            "images_unchanged": images() == before_images,
            "run_folder_removed": not folder.exists(),
        }
        for key, value in checks.items():
            result[key] = result.get(key, True) and value
        failed = [key for key, value in checks.items() if not value]
    assert not failed, f"the teardown found: {', '.join(failed)}"


def make_library(run: Run, stub: StubLrclib, run_cli: RunCli) -> None:
    """Build the library with the real plyrix: A synced, P plain, and L with no sidecar yet."""
    run.music.mkdir(mode=0o755)
    for album, name in ALBUMS:
        (run.music / album).mkdir(mode=0o755)
        shutil.copyfile(FIXTURES / name, run.music / album / name)
    run.baseline = audio_hashes(run.music)
    assert len(run.baseline) == len(ALBUMS)
    write_sidecar(run, stub, run_cli, "A", RECORD)
    write_sidecar(run, stub, run_cli, "P", PLAIN_RECORD)
    assert (run.music / "A" / "t.lrc").is_file()
    assert (run.music / "P" / "t.txt").is_file()
    assert not list((run.music / "L").glob("*.lrc")) and not list((run.music / "L").glob("*.txt"))


def write_sidecar(
    run: Run, stub: StubLrclib, run_cli: RunCli, album: str, record: dict[str, object]
) -> None:
    """Run the real plyrix over one album folder against the stub LRCLIB serving record."""
    stub.body = record
    proc = run_cli(
        ["run", run.music / album],
        env={"PLYRIX_LRCLIB_URL": stub.base_url, "PLYRIX_MUSIC_ROOT": str(run.music)},
    )
    assert proc.returncode == 0, f"plyrix run exited {proc.returncode}"


def start_container(name: str, image: str, port: int, inside: int, *args: str) -> None:
    started = docker(
        "run", "-d", "--pull", "never", "--name", name,
        "--user", f"{os.getuid()}:{os.getgid()}",
        "-p", f"127.0.0.1:{port}:{inside}",
        *args, image,
    )  # fmt: skip
    assert started.returncode == 0, f"the throwaway {name} didn't start"


class Navidrome:
    """The throwaway Navidrome's Subsonic API, as an admin made by the gate."""

    def __init__(self, run: Run, variant: str) -> None:
        self.base = f"http://127.0.0.1:{NAVIDROME_PORT}"
        self.user = "gate"
        self.password = secrets.token_urlsafe(24)
        self.songs: dict[str, str] = {}
        data = run.folder / "navidrome"
        data.mkdir(mode=0o755)
        env = [
            "-e", "ND_MUSICFOLDER=/music",
            "-e", "ND_ENABLEINSIGHTSCOLLECTOR=false",
            "-e", "ND_ENABLEEXTERNALSERVICES=false",
        ]  # fmt: skip
        if variant == "watcher-masked":
            env += ["-e", "ND_SCANNER_WATCHERWAIT=3600s"]
        start_container(
            NAVIDROME_NAME, NAVIDROME_IMAGE, NAVIDROME_PORT, 4533,
            "-v", f"{data}:/data", "-v", f"{run.music}:/music:ro", *env,
        )  # fmt: skip
        assert poll(self.up, START_TIMEOUT) is not None, "Navidrome didn't start in time"
        status, _ = call(
            "POST",
            f"{self.base}/auth/createAdmin",
            {"username": self.user, "password": self.password},
        )
        assert status == 200, f"Navidrome refused the admin: {status}"
        self.version = str(self.rest("getOpenSubsonicExtensions")["serverVersion"])
        assert poll(self.scanned, SCAN_TIMEOUT) is not None, "Navidrome didn't scan in time"
        self.songs = self.find_songs()

    def up(self) -> bool:
        return call("GET", f"{self.base}/ping")[0] == 200

    def rest(self, name: str, **params: str) -> dict[str, Any]:
        query = urllib.parse.urlencode(
            {"u": self.user, "p": self.password, "v": "1.16.1", "c": "plyrix-gate", "f": "json"}
            | params
        )
        status, body = call("GET", f"{self.base}/rest/{name}?{query}")
        assert status == 200 and body, f"Navidrome's {name} answered {status}"
        answer = body["subsonic-response"]
        assert answer["status"] == "ok", f"Navidrome's {name} failed"
        return dict(answer)

    def scanned(self) -> bool:
        if self.rest("getScanStatus")["scanStatus"]["scanning"]:
            return False
        return len(self.find_songs()) == len(ALBUMS)

    def find_songs(self) -> dict[str, str]:
        """Return each song's id, by the name of the album folder it is in."""
        found = self.rest("search3", query="", songCount="20").get("searchResult3", {})
        return {BY_SUFFIX[song["suffix"]]: str(song["id"]) for song in found.get("song", [])}

    def lyrics(self, album: str) -> bool | None:
        """Return None when the song has no lyrics, else whether they are synced."""
        answer = self.rest("getLyricsBySongId", id=self.songs[album])
        listed = answer.get("lyricsList", {}).get("structuredLyrics", [])
        if not listed or not listed[0].get("line"):
            return None
        return bool(listed[0]["synced"])

    def scan(self, full: bool) -> None:
        self.rest("startScan", fullScan="true" if full else "false")

    def setting(self, variant: str) -> str:
        return "ND_SCANNER_WATCHERWAIT=3600s" if variant == "watcher-masked" else "default watcher"


class Jellyfin:
    """The throwaway Jellyfin's API, as a user made by the gate, over a music library of its own."""

    def __init__(self, run: Run, variant: str) -> None:
        self.base = f"http://127.0.0.1:{JELLYFIN_PORT}"
        self.monitor = variant == "monitor-on"
        self.kicked = False
        self.auth = ""
        self.songs: dict[str, str] = {}
        config, cache = run.folder / "jellyfin-config", run.folder / "jellyfin-cache"
        config.mkdir(mode=0o755)
        cache.mkdir(mode=0o755)
        start_container(
            JELLYFIN_NAME, JELLYFIN_IMAGE, JELLYFIN_PORT, 8096,
            "-v", f"{config}:/config", "-v", f"{cache}:/cache",
            "-v", f"{run.music}:/media/music:ro",
        )  # fmt: skip
        assert poll(self.up, START_TIMEOUT) is not None, "Jellyfin didn't start in time"
        self.version = str(call("GET", f"{self.base}/System/Info/Public")[1]["Version"])
        self.sign_in()
        self.create_library()
        # Now and then the scan the library's creation asks for doesn't run, and nothing lists.
        self.kicked = poll(self.listed, KICK_AFTER) is None
        if self.kicked:
            self.refresh_library()
        assert poll(self.listed, SCAN_TIMEOUT) is not None, "Jellyfin didn't scan in time"
        self.songs = self.find_songs()

    def up(self) -> bool:
        # Jellyfin answers 200 with an empty body while it is still starting.
        status, body = call("GET", f"{self.base}/System/Info/Public")
        return status == 200 and isinstance(body, dict) and "Version" in body

    def ok(self, method: str, path: str, body: object = None) -> Any:
        """Send one request, and return the JSON answer of a 2xx status."""
        status, answer = call(method, self.base + path, body, {"Authorization": self.auth})
        assert 200 <= status < 300, f"Jellyfin's {method} answered {status}"
        return answer

    def sign_in(self) -> None:
        """Run the first-start wizard, then sign in as the user it makes."""
        password = secrets.token_urlsafe(24)
        client = 'MediaBrowser Client="plyrix-gate", Device="gate", DeviceId="plyrix-gate-1"'
        self.auth = client + ', Version="0.0.1"'
        self.ok(
            "POST",
            "/Startup/Configuration",
            {"UICulture": "en-US", "MetadataCountryCode": "US", "PreferredMetadataLanguage": "en"},
        )
        self.ok("GET", "/Startup/User")
        self.ok("POST", "/Startup/User", {"Name": "gate", "Password": password})
        self.ok(
            "POST",
            "/Startup/RemoteAccess",
            {"EnableRemoteAccess": False, "EnableAutomaticPortMapping": False},
        )
        self.ok("POST", "/Startup/Complete")
        signed = self.ok("POST", "/Users/AuthenticateByName", {"Username": "gate", "Pw": password})
        self.auth = f'MediaBrowser Token="{signed["AccessToken"]}"'

    def create_library(self) -> None:
        """Make the music library, with real-time monitoring set when it is made (Pitfall 7)."""
        query = urllib.parse.urlencode(
            {
                "name": "Music",
                "collectionType": "music",
                "paths": "/media/music",
                "refreshLibrary": "true",
            }
        )
        options = {"EnableRealtimeMonitor": self.monitor, "EnableInternetProviders": False}
        self.ok("POST", f"/Library/VirtualFolders?{query}", {"LibraryOptions": options})

    def items(self) -> list[dict[str, Any]]:
        query = "Recursive=true&IncludeItemTypes=Audio&Fields=Path"
        return list(self.ok("GET", f"/Items?{query}")["Items"])

    def listed(self) -> bool:
        return len(self.items()) == len(ALBUMS)

    def find_songs(self) -> dict[str, str]:
        """Return each song's id, by the name of the album folder it is in."""
        return {Path(item["Path"]).parent.name: str(item["Id"]) for item in self.items()}

    def lyrics(self, album: str) -> bool | None:
        """Return None when the song has no lyrics, else whether they are timed."""
        status, body = call(
            "GET",
            f"{self.base}/Audio/{self.songs[album]}/Lyrics",
            headers={"Authorization": self.auth},
        )
        if status == 404:
            return None
        assert status == 200 and body, f"Jellyfin's lyrics answered {status}"
        lines = body["Lyrics"]
        if not lines:
            return None
        return any(line.get("Start") is not None for line in lines)

    def has_lyrics(self, album: str) -> bool:
        return bool(
            [item for item in self.items() if item["Id"] == self.songs[album]][0]["HasLyrics"]
        )

    def idle(self) -> bool:
        tasks = self.ok("GET", "/ScheduledTasks")
        return all(task["State"] != "Running" for task in tasks if task["Key"] == "RefreshLibrary")

    def refresh_library(self) -> None:
        self.ok("POST", "/Library/Refresh")

    def refresh_item(self, album: str) -> None:
        self.ok(
            "POST",
            f"/Items/{self.songs[album]}/Refresh?metadataRefreshMode=Default&imageRefreshMode=Default",
        )

    def setting(self, variant: str) -> str:
        return f"EnableRealtimeMonitor={str(self.monitor).lower()}"


Server = Navidrome | Jellyfin


def finish(result: dict[str, Any], entry: dict[str, Any]) -> None:
    """Keep one variant's findings, and print them as one line."""
    text = json.dumps(entry, sort_keys=True)
    assert CANARY not in text and "/run-" not in text
    result["variants"].append(entry)
    print(text)


def entry_for(
    result: dict[str, Any], server: Server, image: str, variant: str, **found: object
) -> dict[str, Any]:
    return {
        "server": "navidrome" if isinstance(server, Navidrome) else "jellyfin",
        "version": server.version,
        "image": image,
        "date": result["date"],
        "variant": variant,
        "setting": server.setting(variant),
        **({"first_scan_refreshed": server.kicked} if isinstance(server, Jellyfin) else {}),
        **found,
    }


def shows_first_scan(server: Server) -> dict[str, bool]:
    """Assert that A's lyrics are timed, P's are plain and L has none, and return what showed."""
    # Jellyfin probes the files one after another, so a song may show a moment after the first.
    assert poll(lambda: server.lyrics("A") is True, SHOW_TIMEOUT) is not None, (
        "the server doesn't show plyrix's .lrc as timed lyrics"
    )
    assert poll(lambda: server.lyrics("P") is False, SHOW_TIMEOUT) is not None, (
        "the server doesn't show plyrix's .txt as plain lyrics"
    )
    assert server.lyrics("L") is None, "the server shows lyrics for a track with no sidecar"
    return {"shows_lrc": True, "shows_txt": True}


def test_navidrome_shows_plyrixs_lrc_at_first_scan(
    run_folder: Run, stub_lrclib: StubLrclib, run_cli: RunCli, result: dict[str, Any]
) -> None:
    make_library(run_folder, stub_lrclib, run_cli)
    server = Navidrome(run_folder, "default")
    assert server.lyrics("A") is True, "Navidrome doesn't show plyrix's .lrc as synced lyrics"
    finish(result, entry_for(result, server, NAVIDROME_IMAGE, "default", shows_lrc=True))


def test_navidrome_shows_plyrixs_txt_at_first_scan(
    run_folder: Run, stub_lrclib: StubLrclib, run_cli: RunCli, result: dict[str, Any]
) -> None:
    make_library(run_folder, stub_lrclib, run_cli)
    server = Navidrome(run_folder, "default")
    assert server.lyrics("P") is False, "Navidrome doesn't show plyrix's .txt as plain lyrics"
    finish(result, entry_for(result, server, NAVIDROME_IMAGE, "default", shows_txt=True))


def test_jellyfin_shows_plyrixs_sidecars_at_first_scan(
    run_folder: Run, stub_lrclib: StubLrclib, run_cli: RunCli, result: dict[str, Any]
) -> None:
    make_library(run_folder, stub_lrclib, run_cli)
    server = Jellyfin(run_folder, "monitor-on")
    shown = shows_first_scan(server)
    assert server.has_lyrics("A") and server.has_lyrics("P") and not server.has_lyrics("L")
    finish(result, entry_for(result, server, JELLYFIN_IMAGE, "monitor-on", **shown))


def climb(
    rungs: list[tuple[str, Callable[[], None], int]], shows: Callable[[], bool]
) -> tuple[str, int]:
    """Try each action from the cheapest, and return the first that made the lyrics show."""
    for name, act, wait in rungs:
        act()
        seconds = poll(shows, wait)
        if seconds is not None:
            return name, seconds
    return "not noticed", 0


def notice_later(
    run: Run,
    stub: StubLrclib,
    run_cli: RunCli,
    result: dict[str, Any],
    server: Server,
    image: str,
    variant: str,
) -> None:
    """Add L's sidecar after the first scan, and record which action made the server show it."""
    shown = shows_first_scan(server)
    write_sidecar(run, stub, run_cli, "L", RECORD)
    assert (run.music / "L" / "t.lrc").is_file()
    rungs: list[tuple[str, Callable[[], None], int]] = [("nothing", lambda: None, 180)]
    if isinstance(server, Navidrome):
        rungs += [
            ("quick scan", lambda: server.scan(full=False), 120),
            ("full scan", lambda: server.scan(full=True), 120),
        ]
    else:
        rungs += [
            ("library refresh", server.refresh_library, 120),
            ("item refresh", lambda: server.refresh_item("L"), 120),
        ]
    action, seconds = climb(rungs, lambda: server.lyrics("L") is True)
    finish(
        result,
        entry_for(result, server, image, variant, **shown, added_later=action, seconds=seconds),
    )


@pytest.mark.parametrize("variant", ["default", "watcher-masked"])
def test_navidrome_notices_a_sidecar_added_later(
    variant: str,
    run_folder: Run,
    stub_lrclib: StubLrclib,
    run_cli: RunCli,
    result: dict[str, Any],
) -> None:
    make_library(run_folder, stub_lrclib, run_cli)
    server = Navidrome(run_folder, variant)
    notice_later(run_folder, stub_lrclib, run_cli, result, server, NAVIDROME_IMAGE, variant)


@pytest.mark.parametrize("variant", ["monitor-off", "monitor-on"])
def test_jellyfin_notices_a_sidecar_added_later(
    variant: str,
    run_folder: Run,
    stub_lrclib: StubLrclib,
    run_cli: RunCli,
    result: dict[str, Any],
) -> None:
    make_library(run_folder, stub_lrclib, run_cli)
    server = Jellyfin(run_folder, variant)
    assert poll(server.idle, SCAN_TIMEOUT) is not None, "Jellyfin's first scan didn't finish"
    notice_later(run_folder, stub_lrclib, run_cli, result, server, JELLYFIN_IMAGE, variant)
