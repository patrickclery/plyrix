"""Compose install gate: the one-file install, run from the Quickstart's own commands.

Docker tests are skipped unless PLYRIX_COMPOSE_GATE names a scratch folder, and never run in hosted
CI; the static tests run everywhere. The gate uses the compose project plyrix-gate-install (set
through COMPOSE_PROJECT_NAME, never plyrix), LRCLIB loopback port 13302, and a dumps container of
its own published on the docker bridge address at port 13303, because a host firewall can drop a
container's requests to a server on the host. It never touches another container, and serves only
an invented dump.

The install test runs compose.yaml alone. Before the release exists, the plyrix image that file
pins is built from the working tree and tagged as exactly that name, so compose pulls nothing; the
anonymous pull of the published image is Phase 6's proof. The gate refuses to start when an image
of that name is already on the host, and removes only the tag it made.
"""

import contextlib
import hashlib
import inspect
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import pytest

import plyrix
from conftest import cli_env, copy_track
from lrclib_fixture import gz_bytes, insert_tracks, listed, listing, make_db

pytestmark = pytest.mark.compose_install

CHECKOUT = Path(__file__).resolve().parents[2]
PROJECT = "plyrix-gate-install"
LRCLIB_PORT = 13302
DUMPS_PORT = 13303
DUMPS_NAME = "plyrix-gate-install-dumps"
FLAG = "PLYRIX_COMPOSE_GATE"
# Another measurement's project, which may be running while this gate is.
OTHER_PROJECTS = {"plyrix-measure"}
# Docker's own names for a container started without --name: adjective_surname.
GENERATED_NAME = re.compile(r"^[a-z]+_[a-z]+$")
# Every name compose.yaml reads, so the gate can keep the host's values of them out of its runs.
COMPOSE_VARIABLES = frozenset(
    re.findall(r"\$\{([A-Za-z0-9_]+)", (CHECKOUT / "compose.yaml").read_text(encoding="utf-8"))
)
# A one-file install's .env sets no LRCLIB_DUMP_VARIANT, so the setup loads the Classic edition.
DUMP_NAME = "lrclib-db-dump-classic-20261030T182259Z.sqlite3.gz"
BUILD_TIMEOUT = 1800
RUN_TIMEOUT = 900
UP_TIMEOUT = 3600
# The release files the Quickstart fetches. Before the release exists the tag is not there to fetch.
RELEASE_URL_PREFIX = f"https://raw.githubusercontent.com/patrickclery/plyrix/v{plyrix.__version__}/"


def quickstart_blocks() -> tuple[str, ...]:
    """Return the sh blocks of README's `### Quickstart`, in order: what the gate runs."""
    readme = (CHECKOUT / "README.md").read_text(encoding="utf-8")
    start = readme.index("### Quickstart")
    section = readme[start : readme.index("\n### ", start + 1)]
    return tuple(re.findall(r"^```sh\n(.*?)^```$", section, flags=re.DOTALL | re.MULTILINE))


# The Quickstart's four command blocks, in order, read from README so the gate runs what it states.
QUICKSTART_BLOCKS = quickstart_blocks()
# The plyrix-image services whose image, pull policy and lack of a build the gate checks.
PLYRIX_SERVICES = ("lrclib-setup", "plyrix-watch", "plyrix-cron")

needs_gate = pytest.mark.skipif(
    not os.environ.get(FLAG), reason=f"set {FLAG} to a scratch folder for the throwaway project"
)


def docker(*args: str, timeout: int = 600) -> subprocess.CompletedProcess[str]:
    if shutil.which("docker") is None:
        pytest.fail(f"{FLAG} is set but docker is not on PATH")
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=False, timeout=timeout
    )


def containers() -> dict[str, tuple[str, str, str]]:
    """Return each container's name with its ID, state and compose project."""
    proc = docker(
        "ps", "-a", "--no-trunc",
        "--format", '{{.Names}}\t{{.ID}}\t{{.State}}\t{{.Label "com.docker.compose.project"}}',
    )  # fmt: skip
    assert proc.returncode == 0, "docker ps failed"
    listed_containers = {}
    for line in proc.stdout.splitlines():
        name, ident, state, project = line.split("\t")
        listed_containers[name] = (ident, state, project)
    return listed_containers


def bridge_address() -> str:
    """Return the docker bridge's gateway, where the dumps container is published."""
    proc = docker("network", "inspect", "bridge", "--format", "{{(index .IPAM.Config 0).Gateway}}")
    address = proc.stdout.strip()
    if proc.returncode != 0 or not address:
        pytest.fail("the docker bridge network has no gateway address to publish the dumps on")
    return address


def gate_env(base: Mapping[str, str]) -> dict[str, str]:
    """Return base without the variables compose reads or sets, and with the gate's project.

    base comes from conftest.cli_env, as every child's environment does, so no inherited PLYRIX_
    name reaches a child either.
    """
    kept = {
        name: value
        for name, value in base.items()
        if name not in COMPOSE_VARIABLES and not name.startswith("COMPOSE_")
    }
    return kept | {"COMPOSE_PROJECT_NAME": PROJECT}


def serve_dump(folder: Path) -> tuple[str, bytes]:
    """Write an invented dump and its listing into folder, and return the name and database."""
    with tempfile.TemporaryDirectory(prefix="served-") as build:
        database = make_db(Path(build) / "db.sqlite3", 4)
        insert_tracks(database, [("Fixture Artist", "Fixture Title")])
        # The row is t.flac's own tags and length, so a run over the library finds it.
        with contextlib.closing(sqlite3.connect(database)) as connection, connection:
            connection.execute(
                "UPDATE tracks SET album_name = 'Fixture Album', "
                "album_name_lower = 'fixture album', duration = 3.0"
            )
        payload = gz_bytes(database)
        raw = database.read_bytes()
    (folder / DUMP_NAME).write_bytes(payload)
    (folder / "listing").write_bytes(listing(listed(DUMP_NAME, len(payload))))
    return DUMP_NAME, raw


def wait_for(check: Callable[[], bool], timeout: float = 60) -> bool:
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        if check():
            return True
        time.sleep(0.5)
    return False


def listing_answers(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=5) as answer:  # noqa: S310
            return bool(answer.status == 200)
    except (urllib.error.URLError, OSError):
        return False


def start_dumps(image: str, folder: Path) -> tuple[str, str]:
    """Serve folder from the dumps container, and return the listing URL and the base URL."""
    address = bridge_address()
    started = docker(
        "run", "-d", "--pull", "never", "--name", DUMPS_NAME,
        "--user", f"{os.getuid()}:{os.getgid()}",
        "-p", f"{address}:{DUMPS_PORT}:8000",
        "-v", f"{folder}:/srv:ro",
        "--entrypoint", "python",
        image, "-m", "http.server", "8000", "--directory", "/srv",
    )  # fmt: skip
    assert started.returncode == 0, started.stderr
    base = f"http://{address}:{DUMPS_PORT}"
    assert wait_for(lambda: listing_answers(f"{base}/listing")), (
        "the dumps container never answered"
    )
    return f"{base}/listing", base


def dumps_requests() -> int:
    """Return how many requests the dumps container has logged."""
    proc = docker("logs", DUMPS_NAME)
    assert proc.returncode == 0, proc.stderr
    return len(re.findall(r'"(?:GET|HEAD) /', proc.stdout + proc.stderr))


@dataclass
class Run:
    """One gate run's folder, how to bring its compose project down, and the image it made."""

    path: Path
    compose: list[str] = field(default_factory=list)
    # Where `down` runs, for a project that reads the compose.yaml and .env in its own folder.
    cwd: Path | None = None
    # The image that clears files another uid owns; own_image is a tag this run made, removed last.
    cleanup_image: str = "plyrix:local"
    own_image: str = ""

    def env_file(self, **values: str) -> Path:
        """Write the run's gate.env and return it."""
        target = self.path / "gate.env"
        target.write_text(
            "".join(f"{name}={value}\n" for name, value in values.items()), encoding="utf-8"
        )
        return target


def sha256_of_files(folder: Path) -> dict[str, str]:
    return {
        path.relative_to(folder).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def outside_the_project(
    listed_containers: Mapping[str, tuple[str, str, str]],
) -> dict[str, tuple[str, str, str]]:
    return {
        name: entry
        for name, entry in listed_containers.items()
        if name != DUMPS_NAME
        and entry[2] != PROJECT
        and entry[2] not in OTHER_PROJECTS
        and not GENERATED_NAME.fullmatch(name)
    }


def from_working_tree(block: str) -> str:
    """Return block with the release URL prefix pointing at this checkout.

    The gate's one change to a command's text: before the release exists, the tag the Quickstart
    fetches its two files from does not, so curl reads them from the working tree instead.
    """
    return block.replace(RELEASE_URL_PREFIX, f"file://{CHECKOUT}/")


def pinned_image() -> str:
    """Return the plyrix image compose.yaml pins, from its one non-comment line naming it."""
    lines = [
        line
        for line in (CHECKOUT / "compose.yaml").read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#") and "ghcr.io/patrickclery/plyrix:" in line
    ]
    assert len(lines) == 1, "compose.yaml must name the plyrix image on exactly one line"
    found = re.search(r"ghcr\.io/patrickclery/plyrix:[^\s\"']+", lines[0])
    assert found is not None
    return found.group(0)


def refuse_existing_image(image: str) -> None:
    """Fail naming image when it is already on the host: the gate never stands in for, or removes,
    an image it did not make."""
    if docker("image", "inspect", image).returncode == 0:
        pytest.fail(f"an image named {image} is already on this host; the gate changes nothing")


def answer_env(env_file: Path, run: Path, listing_url: str, base_url: str) -> None:
    """Fill in .env as a stranger does: the three folders, the port, the users, the served dump."""
    text = env_file.read_text(encoding="utf-8")
    for name, folder in (
        ("MUSIC_ROOT", "music"),
        ("LRCLIB_DATA", "lrclib"),
        ("STATE_DIR", "state"),
    ):
        text, count = re.subn(rf"^{name}=.*$", f"{name}={run / folder}", text, flags=re.MULTILINE)
        assert count == 1, f".env.example must set {name} on one line"
    ids = f"{os.getuid()}:{os.getgid()}"
    # A cron line as compose's dotenv takes it, unquoted with spaces, which no shell could source.
    text += (
        f"LRCLIB_PORT={LRCLIB_PORT}\nLRCLIB_USER={ids}\nCONTAINER_USER={ids}\n"
        f"LRCLIB_DUMP_LISTING={listing_url}\nLRCLIB_DUMP_BASE={base_url}\n"
        "CRON_SCHEDULE=0 3 * * *\n"
    )
    env_file.write_text(text, encoding="utf-8")


def run_block(block: str, cwd: Path, timeout: int = 600) -> subprocess.CompletedProcess[str]:
    """Run one Quickstart block as a bash script in cwd, under the gate's own compose project."""
    return subprocess.run(
        ["bash", "-e", "-c", from_working_tree(block)],
        cwd=cwd, env=gate_env(cli_env(cwd, {})), stdin=subprocess.DEVNULL,
        capture_output=True, text=True, check=False, timeout=timeout,
    )  # fmt: skip


def compose(*args: str, cwd: Path, timeout: int = 600) -> subprocess.CompletedProcess[str]:
    """Run `docker compose` with no -f, in the folder the Quickstart made."""
    return subprocess.run(
        ["docker", "compose", *args],
        cwd=cwd, env=gate_env(cli_env(cwd, {})), stdin=subprocess.DEVNULL,
        capture_output=True, text=True, check=False, timeout=timeout,
    )  # fmt: skip


def service_health(service: str, cwd: Path) -> str:
    """Return a service's container health, or 'none' when it has no healthcheck or container."""
    listed_ids = compose("ps", "-q", service, cwd=cwd).stdout.split()
    if not listed_ids:
        return "none"
    proc = docker(
        "inspect", "--format",
        "{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}", listed_ids[0],
    )  # fmt: skip
    return proc.stdout.strip() or "none"


def image_id(name: str) -> str:
    proc = docker("image", "inspect", "--format", "{{.Id}}", name)
    assert proc.returncode == 0, f"no image named {name}"
    return proc.stdout.strip()


def project_images() -> dict[str, tuple[str, str]]:
    """Return each of the gate project's containers' configured image name and image ID."""
    proc = docker("ps", "-a", "--filter", f"label=com.docker.compose.project={PROJECT}", "-q")
    found: dict[str, tuple[str, str]] = {}
    for ident in proc.stdout.split():
        info = docker("inspect", "--format", "{{.Name}}\t{{.Config.Image}}\t{{.Image}}", ident)
        name, configured, built = info.stdout.strip().split("\t")
        found[name.lstrip("/")] = (configured, built)
    return found


def audio_hashes(folder: Path) -> dict[str, str]:
    return {name: sha for name, sha in sha256_of_files(folder).items() if name.endswith(".flac")}


@pytest.fixture
def run_folder(tmp_path: Path) -> Iterator[Run]:
    """A fresh run folder, with a teardown that always runs and checks nothing else changed."""
    scratch = Path(os.environ[FLAG]).resolve()
    if not scratch.is_dir():
        pytest.fail(f"{FLAG} is not a folder")
    before = containers()
    if DUMPS_NAME in before:
        pytest.fail(f"a container named {DUMPS_NAME} already exists")
    run = Run(Path(tempfile.mkdtemp(prefix="run-", dir=scratch)))
    try:
        yield run
    finally:
        docker("rm", "-f", DUMPS_NAME)
        if run.compose:
            subprocess.run(
                [*run.compose, "down", "-v", "--remove-orphans"],
                env=gate_env(cli_env(tmp_path, {})),
                cwd=run.cwd,
                capture_output=True,
                check=False,
                timeout=300,
            )
        try:
            shutil.rmtree(run.path)
        except OSError:
            # Files another uid owns, removed through the image that made them.
            docker(
                "run", "--rm", "--pull", "never", "--user", "0", "--entrypoint", "sh",
                "-v", f"{run.path}:/run-folder", run.cleanup_image,
                "-c", "rm -rf /run-folder/* /run-folder/.[!.]*",
            )  # fmt: skip
            shutil.rmtree(run.path, ignore_errors=True)
        if run.own_image and docker("image", "inspect", run.own_image).returncode == 0:
            docker("image", "rm", run.own_image)
        after = containers()
        assert DUMPS_NAME not in after
        assert not run.path.exists()
        assert not run.own_image or docker("image", "inspect", run.own_image).returncode != 0, (
            f"the gate's tag {run.own_image} is still on the host"
        )
        assert outside_the_project(after) == outside_the_project(before), (
            "a container outside the gate's project changed"
        )


@needs_gate
def test_a_checkout_loads_a_dump_through_the_setup_service_then_skips(run_folder: Run) -> None:
    path = run_folder.path
    for name in ("music", "lrclib", "state", "served"):
        (path / name).mkdir()
    ids = f"{os.getuid()}:{os.getgid()}"
    run_folder.compose = [
        "docker", "compose",
        "-f", str(CHECKOUT / "compose.yaml"),
        "-f", str(CHECKOUT / "compose.build.yaml"),
        "--env-file", str(path / "gate.env"),
    ]  # fmt: skip
    env = gate_env(cli_env(path, {}))

    # The first env file has no dump host yet; the build needs only the three paths.
    run_folder.env_file(
        MUSIC_ROOT=str(path / "music"),
        LRCLIB_DATA=str(path / "lrclib"),
        STATE_DIR=str(path / "state"),
        LRCLIB_USER=ids,
        CONTAINER_USER=ids,
    )
    built = subprocess.run(
        [*run_folder.compose, "build", "lrclib-setup"],
        env=env, capture_output=True, text=True, check=False, timeout=BUILD_TIMEOUT,
    )  # fmt: skip
    assert built.returncode == 0, built.stderr[-2000:]

    name, database = serve_dump(path / "served")
    listing_url, base_url = start_dumps("plyrix:local", path / "served")
    run_folder.env_file(
        MUSIC_ROOT=str(path / "music"),
        LRCLIB_DATA=str(path / "lrclib"),
        STATE_DIR=str(path / "state"),
        LRCLIB_USER=ids,
        CONTAINER_USER=ids,
        LRCLIB_DUMP_LISTING=listing_url,
        LRCLIB_DUMP_BASE=base_url,
    )
    setup = [*run_folder.compose, "run", "--rm", "-T", "lrclib-setup"]

    first = subprocess.run(
        setup, env=env, capture_output=True, text=True, check=False, timeout=RUN_TIMEOUT
    )

    assert first.returncode == 0, first.stdout + first.stderr
    assert f"lrclib-setup: loading {name}" in first.stdout
    assert f"lrclib-setup: {name} is loaded" in first.stdout
    assert f"lrclib-setup: plyrix recorded {name} as LRCLIB's live dump" in first.stdout
    assert (path / "lrclib" / "db.sqlite3").read_bytes() == database

    requests = dumps_requests()
    before = sha256_of_files(path / "lrclib")

    second = subprocess.run(
        setup, env=env, capture_output=True, text=True, check=False, timeout=RUN_TIMEOUT
    )

    assert second.returncode == 0, second.stdout + second.stderr
    assert (
        second.stdout.strip()
        .splitlines()[-1]
        .startswith("lrclib-setup: LRCLIB_DATA already holds a database")
    )
    assert dumps_requests() == requests
    assert sha256_of_files(path / "lrclib") == before


@needs_gate
def test_the_one_file_install_ends_with_lyrics_beside_the_tracks(run_folder: Run) -> None:
    image = pinned_image()
    refuse_existing_image(image)
    run_folder.own_image = image
    built = docker("build", "-q", "-t", image, str(CHECKOUT), timeout=BUILD_TIMEOUT)
    assert built.returncode == 0, built.stderr[-2000:]
    built_id = image_id(image)

    path = run_folder.path
    folder = path / "plyrix"
    run_folder.compose = ["docker", "compose"]
    run_folder.cwd = folder
    run_folder.cleanup_image = image
    (path / "served").mkdir()
    name, _database = serve_dump(path / "served")
    listing_url, base_url = start_dumps(image, path / "served")

    # Block 1: the folder and the two release files, then the stranger's answers.
    one = run_block(QUICKSTART_BLOCKS[0], path)
    assert one.returncode == 0, one.stdout + one.stderr
    answer_env(folder / ".env", folder, listing_url, base_url)
    two = run_block(QUICKSTART_BLOCKS[1], folder)
    assert two.returncode == 0, two.stdout + two.stderr
    (folder / "config" / "plyrix" / "config.toml").write_text(
        "watch_settle = 2\n", encoding="utf-8"
    )
    music = folder / "music"
    first = copy_track(music, "A")
    audio_before = audio_hashes(music)
    assert audio_before and first.is_file()

    # Compose runs compose.yaml alone, as the pinned image, with nothing to pull or build.
    assert sorted(entry.name for entry in folder.glob("*compose*")) == ["compose.yaml"]
    configured = compose("config", "--format", "json", cwd=folder)
    assert configured.returncode == 0, configured.stderr
    model = json.loads(configured.stdout)
    assert model["name"] == PROJECT
    for service in PLYRIX_SERVICES:
        entry = model["services"][service]
        assert entry["image"] == image
        assert entry["pull_policy"] == "missing"
        assert "build" not in entry

    # Block 3: the first `up -d` loads the dump, builds and starts LRCLIB, and starts the services.
    three = run_block(QUICKSTART_BLOCKS[2], folder, UP_TIMEOUT)
    assert three.returncode == 0, three.stdout + three.stderr
    # The prose after block 3 sends the reader to these two commands, without -f for the logs.
    followed = compose("logs", "lrclib-setup", cwd=folder)
    assert followed.returncode == 0, followed.stderr
    shown = compose("ps", cwd=folder)
    assert shown.returncode == 0 and "lrclib" in shown.stdout, shown.stdout + shown.stderr
    setup_log = compose("logs", "--no-log-prefix", "lrclib-setup", cwd=folder).stdout
    assert f"lrclib-setup: loading {name}" in setup_log
    assert f"lrclib-setup: {name} is loaded" in setup_log
    assert f"lrclib-setup: plyrix recorded {name} as LRCLIB's live dump" in setup_log
    assert wait_for(lambda: service_health("lrclib", folder) == "healthy", 600), (
        "LRCLIB not healthy"
    )
    assert wait_for(lambda: service_health("plyrix-watch", folder) == "healthy", 300), (
        "plyrix-watch not healthy"
    )
    from_pinned = {n: ids for n, ids in project_images().items() if ids[0] == image}
    assert len(from_pinned) >= len(PLYRIX_SERVICES), from_pinned
    assert {ids[1] for ids in from_pinned.values()} == {built_id}, "a container ran another image"
    listed_all = compose("ps", "-a", "--services", cwd=folder).stdout.split()
    running = compose("ps", "--services", "--status", "running", cwd=folder).stdout.split()
    assert {"plyrix-watch", "plyrix-cron"} <= set(running)
    assert "plyrix" not in listed_all

    # Block 4: the first run writes A's sidecar; B, copied in later, is the watcher's.
    four = run_block(QUICKSTART_BLOCKS[3], folder, RUN_TIMEOUT)
    assert four.returncode == 0, four.stdout + four.stderr
    sidecar = music / "A" / "t.lrc"
    assert sidecar.is_file(), four.stdout + four.stderr
    assert "invented line" in sidecar.read_text(encoding="utf-8")
    copy_track(music, "B")
    assert wait_for((music / "B" / "t.lrc").is_file, 120), "the watcher wrote no sidecar for B"

    # A second `up -d` skips the setup and leaves LRCLIB's database as it was.
    database = folder / "lrclib" / "db.sqlite3"
    size, digest = database.stat().st_size, hashlib.sha256(database.read_bytes()).hexdigest()
    started = time.monotonic()
    again = run_block(QUICKSTART_BLOCKS[2], folder, 120)
    assert again.returncode == 0, again.stdout + again.stderr
    assert time.monotonic() - started < 120
    lines = (
        compose("logs", "--no-log-prefix", "lrclib-setup", cwd=folder).stdout.strip().splitlines()
    )
    assert lines[-1].startswith("lrclib-setup: LRCLIB_DATA already holds a database"), lines[-1]
    assert (database.stat().st_size, hashlib.sha256(database.read_bytes()).hexdigest()) == (
        size,
        digest,
    )
    for service in ("plyrix-watch", "plyrix-cron"):
        logs = compose("logs", "--no-log-prefix", service, cwd=folder)
        assert "attempted to load secret file" not in logs.stdout + logs.stderr
    audio_after = audio_hashes(music)
    assert {key: audio_after[key] for key in audio_before} == audio_before


def test_the_gate_uses_its_own_project_port_and_folders() -> None:
    text = Path(__file__).read_text(encoding="utf-8")

    assert PROJECT == "plyrix-gate-install" and PROJECT != "plyrix"
    assert (LRCLIB_PORT, DUMPS_PORT) == (13302, 13303)
    assert FLAG == "PLYRIX_COMPOSE_GATE"
    assert "/" + "tank" not in text
    assert {"MUSIC_ROOT", "LRCLIB_DATA", "STATE_DIR", "LRCLIB_DUMP_LISTING"} <= COMPOSE_VARIABLES
    assert gate_env(
        {"COMPOSE_FILE": "x.yaml", "COMPOSE_PROFILES": "tools", "MUSIC_ROOT": "/m", "PATH": "/bin"}
    ) == {"PATH": "/bin", "COMPOSE_PROJECT_NAME": "plyrix-gate-install"}


def test_the_gate_tags_exactly_the_image_compose_pins() -> None:
    text = Path(__file__).read_text(encoding="utf-8")

    assert pinned_image() == f"ghcr.io/patrickclery/plyrix:{plyrix.__version__}"
    # A literal name with a tag anywhere in this module would let the gate tag another image.
    assert re.findall(r"ghcr\.io/patrickclery/plyrix:[0-9A-Za-z]", text) == []
    assert "docker" in text and "pinned_image()" in text


def test_the_gate_runs_the_quickstart_as_readme_states_it() -> None:
    assert QUICKSTART_BLOCKS == quickstart_blocks()
    assert QUICKSTART_BLOCKS == (
        f"""mkdir plyrix && cd plyrix
curl -fLO {RELEASE_URL_PREFIX}compose.yaml
curl -fLO {RELEASE_URL_PREFIX}.env.example
cp .env.example .env
""",
        """docker compose config --environment |
  sed -n -e 's/^MUSIC_ROOT=//p' -e 's/^LRCLIB_DATA=//p' -e 's/^STATE_DIR=//p' |
  while IFS= read -r d; do mkdir -p "$d"; done
mkdir -p config/plyrix
""",
        "docker compose up -d\n",
        "docker compose run --rm plyrix run\n",
    )


def compose_parsed_env(folder: Path, tmp_path: Path) -> dict[str, Path]:
    """Write folder's compose.yaml and a .env whose three paths only compose's dotenv reads right.

    Compose strips the quotes, the ` #` comment and the CR a plain read of the line keeps. Returns
    the three folders compose resolves.
    """
    shutil.copy(CHECKOUT / "compose.yaml", folder / "compose.yaml")
    env_file = folder / ".env"
    env_file.write_text((CHECKOUT / ".env.example").read_text(encoding="utf-8"), encoding="utf-8")
    answer_env(env_file, folder, "http://127.0.0.1:9/listing", "http://127.0.0.1:9")
    paths = {
        "MUSIC_ROOT": tmp_path / "My Music",
        "LRCLIB_DATA": folder / "lrclib data",
        "STATE_DIR": folder / "state",
    }
    lines = {
        "MUSIC_ROOT": f'MUSIC_ROOT="{paths["MUSIC_ROOT"]}"',
        "LRCLIB_DATA": f"LRCLIB_DATA={paths['LRCLIB_DATA']} # the big disk",
        "STATE_DIR": f"STATE_DIR={paths['STATE_DIR']}\r",
    }
    text = env_file.read_text(encoding="utf-8")
    for name, line in lines.items():
        found = re.findall(rf"^{name}=.*$", text, flags=re.MULTILINE)
        assert len(found) == 1, name
        text = text.replace(found[0], line)
    env_file.write_text(text + "DRAIN_SCHEDULE=*/5 * * * *\n", encoding="utf-8", newline="")
    return paths


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker is not on PATH")
def test_the_folder_block_reads_the_paths_and_runs_no_line_of_env(tmp_path: Path) -> None:
    # Compose's dotenv takes an unquoted cron line, which a shell would run as the command `3`.
    folder = tmp_path / "plyrix"
    folder.mkdir()
    paths = compose_parsed_env(folder, tmp_path)
    tools = tmp_path / "bin"
    tools.mkdir()
    ran = tmp_path / "ran"
    (tools / "3").write_text(f'#!/bin/sh\ntouch "{ran}"\n', encoding="utf-8")
    (tools / "3").chmod(0o755)
    script = QUICKSTART_BLOCKS[1] + 'printf "%s" "${MUSIC_ROOT-unset}"\n'
    base = cli_env(tmp_path, {})

    proc = subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=folder, env=gate_env(base | {"PATH": f"{tools}:{base['PATH']}"}),
        capture_output=True, text=True, check=False, timeout=60,
    )  # fmt: skip

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "unset"
    assert not ran.exists()
    for name, path in paths.items():
        assert path.is_dir(), name
    assert (folder / "config" / "plyrix").is_dir()
    # No stray folder named after a quote, a comment or a CR.
    assert sorted(entry.name for entry in folder.iterdir()) == [
        ".env",
        "compose.yaml",
        "config",
        "lrclib data",
        "state",
    ]


def gnu_sed_posix() -> bool:
    sed = shutil.which("sed")
    if sed is None:
        return False
    probe = subprocess.run(
        [sed, "--posix", "-n", "p"], input="", capture_output=True, text=True, check=False
    )
    return probe.returncode == 0


@pytest.mark.skipif(not gnu_sed_posix(), reason="needs GNU sed, whose --posix stands in for BSD's")
def test_the_folder_block_needs_only_a_posix_sed(tmp_path: Path) -> None:
    # BSD and macOS sed read `\|` in a basic regex as a literal bar, so a GNU-only pattern there
    # matched nothing, made no folder and still exited 0. compose is faked: only sed is checked.
    folder = tmp_path / "plyrix"
    folder.mkdir()
    paths = {
        "MUSIC_ROOT": tmp_path / "My Music",
        "LRCLIB_DATA": folder / "lrclib data",
        "STATE_DIR": folder / "state",
    }
    printed = "".join(f"{name}={path}\n" for name, path in paths.items())
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "docker").write_text(
        f"#!/bin/sh\nprintf '%s' 'COMPOSE_PROJECT_NAME=plyrix\n{printed}LRCLIB_PORT=3300\n'\n",
        encoding="utf-8",
    )
    (tools / "sed").write_text(
        f'#!/bin/sh\nexec {shutil.which("sed")} --posix "$@"\n', encoding="utf-8"
    )
    for tool in ("docker", "sed"):
        (tools / tool).chmod(0o755)

    base = cli_env(tmp_path, {})
    proc = subprocess.run(
        ["sh", "-e", "-c", QUICKSTART_BLOCKS[1]],
        cwd=folder, env=cli_env(tmp_path, {"PATH": f"{tools}:{base['PATH']}"}),
        capture_output=True, text=True, check=False, timeout=60,
    )  # fmt: skip

    assert proc.returncode == 0, proc.stderr
    assert "not portable" not in proc.stderr
    for name, path in paths.items():
        assert path.is_dir(), name
    assert (folder / "config" / "plyrix").is_dir()


def delete_download_command() -> str:
    """Return the Quickstart's command that deletes the kept download, from its prose."""
    readme = (CHECKOUT / "README.md").read_text(encoding="utf-8")
    start = readme.index("### Quickstart")
    section = readme[start : readme.index("\n### ", start + 1)]
    found = re.findall(r"`(rm [^`]*/dl/lrclib-db-dump-\*\.sqlite3\.gz)`", section)
    assert len(found) == 1, found
    return str(found[0])


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker is not on PATH")
def test_the_delete_command_finds_the_download_where_compose_does(tmp_path: Path) -> None:
    folder = tmp_path / "plyrix"
    folder.mkdir()
    paths = compose_parsed_env(folder, tmp_path)
    download = paths["LRCLIB_DATA"] / "dl" / DUMP_NAME
    download.parent.mkdir(parents=True)
    download.write_bytes(b"the kept download")
    kept = paths["LRCLIB_DATA"] / "db.sqlite3"
    kept.write_bytes(b"the live database")

    proc = subprocess.run(
        ["bash", "-e", "-c", delete_download_command()],
        cwd=folder, env=gate_env(cli_env(tmp_path, {})),
        capture_output=True, text=True, check=False, timeout=60,
    )  # fmt: skip

    assert proc.returncode == 0, proc.stderr
    assert not download.exists()
    assert kept.read_bytes() == b"the live database"


def test_the_gate_changes_only_the_release_url() -> None:
    working_tree = f"file://{CHECKOUT}/"

    assert len(QUICKSTART_BLOCKS) == 4
    for block in QUICKSTART_BLOCKS:
        assert from_working_tree(block).replace(working_tree, RELEASE_URL_PREFIX) == block
    assert [block.count(RELEASE_URL_PREFIX) for block in QUICKSTART_BLOCKS] == [2, 0, 0, 0]
    assert QUICKSTART_BLOCKS[0].count("curl -fLO " + RELEASE_URL_PREFIX) == 2
    for block in QUICKSTART_BLOCKS[1:]:
        assert from_working_tree(block) == block
    assert working_tree not in "".join(QUICKSTART_BLOCKS)


def test_the_gate_runs_compose_yaml_alone() -> None:
    host = {name: "x" for name in COMPOSE_VARIABLES} | {
        "COMPOSE_FILE": "other.yaml",
        "COMPOSE_PROFILES": "tools",
        "COMPOSE_PROJECT_NAME": "plyrix",
        "PATH": "/bin",
    }
    own_flag = re.compile(r"(?:^|\s)(?:-f|--file)(?:[\s=]|$)")

    assert gate_env(host) == {"PATH": "/bin", "COMPOSE_PROJECT_NAME": "plyrix-gate-install"}
    assert not [block for block in QUICKSTART_BLOCKS if own_flag.search(block)]
    install = inspect.getsource(test_the_one_file_install_ends_with_lyrics_beside_the_tracks)
    assert '"-f"' not in install and '"--file"' not in install
    assert "compose.build" not in install and "COMPOSE_FILE" not in install


def test_an_image_already_named_as_pinned_stops_the_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []

    def present(*args: str, timeout: int = 600) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setitem(globals(), "docker", present)

    with pytest.raises(pytest.fail.Exception, match=re.escape(pinned_image())):
        refuse_existing_image(pinned_image())

    assert calls == [("image", "inspect", pinned_image())]
