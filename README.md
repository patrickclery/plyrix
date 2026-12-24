# plyrix

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/brand/lockup-dark.svg">
  <img src="assets/brand/lockup.svg" alt="plyrix">
</picture>

Why rely on lyrics services that track your metadata? LRCLIB publishes its whole lyrics database as a free download, so you can host it yourself.

plyrix gives your Plex music library lyrics from your own LRCLIB database, without touching an audio file. It walks a library and writes a `.lrc` beside each track that has synced lyrics and a `.txt` for plain-only ones, and a `.txt` it didn't write is never replaced. plyrix ships no lyrics and no data: you download LRCLIB's database dump yourself, from https://lrclib.net/db-dumps, and every lookup stays on your machine. Tested on ZFS on Linux only.

> [!WARNING]
> ⚠️ plyrix is for people with a lot of disk space. It loads LRCLIB's Classic dump by default, which is 33.9 GB to download and 147.1 GB unpacked (read 2026-12-20), and a first load of it peaked at 183.4 GB, measured 2026-12-20. LRCLIB's Full dump, chosen with `LRCLIB_DUMP_VARIANT=full`, is 78.8 GB to download, and a first load of it peaked at 489.6 GB, measured 2026-12-15.

Try it on a copy of your library first, for example a copy at `/srv/music`.

## Audio safety

The code that reads audio cannot write, and the only writer creates `.lrc` and `.txt` files.

A `.lrc` plyrix didn't write, or that it can't show is unchanged, is never replaced. Removal follows the same rule: plyrix removes only a lyric file it wrote and that is unchanged. The automatic cleanup after a rename never removes anything from a folder left with no audio; `plyrix remove` does, under the path you give it.

Each lyric file gets its audio's permissions, and its owner and group when plyrix is allowed to set them.

## Install

### Disk space

plyrix reads lyrics from a local LRCLIB server loaded with LRCLIB's database dump, and the dump is large. It loads LRCLIB's Classic dump unless you choose Full. Check the space before any step:

| What | Size |
|---|---|
| The Classic dump download | 33.9 GB, compressed |
| The Classic database, unpacked | 147.1 GB |
| A first load of Classic, at its peak | 183.4 GB apparent, measured 2026-12-20: the download and the unpacked database, which sit side by side until LRCLIB is ready, plus the search index LRCLIB builds on its first start. On ZFS with lz4 and `recordsize=16K` that peak took 111.9 GB on disk. |
| Classic, loaded, without the kept download | 149.5 GB apparent, or 78.0 GB on disk on ZFS with lz4 and `recordsize=16K`, measured 2026-12-20 |
| Docker build space, for building both images | Measured 2026-12-15, with both images built: the plyrix image is 307 MB and the LRCLIB image 43.4 MB as `docker images` reports them, or 78.8 MB and 12.2 MB as Docker 29's content sizes. The released plyrix image is pulled, not built, while building LRCLIB's Rust image also fills Docker's build cache. All of it is in Docker's own storage. |

Classic's download and unpacked sizes were read 2026-12-20 from LRCLIB's dump listing and the dump's own header, for the dump of 2026-12-12. Its first load was measured 2026-12-20 on one install by loading that dump into LRCLIB, on ZFS with lz4 and `recordsize=16K`, where Full's was on `recordsize=128K`, so the two on-disk figures are not like for like. LRCLIB's `/api/search` answers only once its search index is ready, while `/api/get` answers at once.

Full is the other edition, chosen with `LRCLIB_DUMP_VARIANT=full`. The Full dump of 2026-12-12 is 78.8 GB to download and 408.4 GB unpacked (read 2026-12-20). Measured 2026-12-15 on one install through this README's Quickstart, tested on ZFS on Linux only, a first load of it peaked at 489.6 GB apparent, as the download is kept until LRCLIB is ready and LRCLIB builds its search index on first start; on ZFS with lz4 compression and `recordsize=128K` that peak took 210.5 GB on disk. Loaded, without the kept download, it was 409.9 GB apparent, or 131.0 GB on disk on the same ZFS pool. Full adds LRCLIB's revision history and the original Lyricsfile (YAML) with word-level timing where available. plyrix writes line-synced `.lrc` and plain `.txt` files only and uses none of that today, so choose Full if you want that data for something else. An install already on Full stays on Full.

### Quickstart

Before step 1, check the room in Disk space above: a first load of the Classic dump needs 183.4 GB apparent, measured 2026-12-20, and one of the Full dump needs 489.6 GB apparent, measured 2026-12-15, with `LRCLIB_DUMP_VARIANT=full` in `.env`. The setup's doctor check stops before it downloads a dump that won't fit. Tested with Docker Compose 5.8.1 and Docker 29.10.1, on Linux. LRCLIB is built from its pinned commit on the first start, which needs GitHub and room in Docker's storage. There is no other compile step.

Make a folder, fetch the two release files and copy the template to `.env`:

```sh
mkdir plyrix && cd plyrix
curl -fLO https://raw.githubusercontent.com/patrickclery/plyrix/v0.1.0/compose.yaml
curl -fLO https://raw.githubusercontent.com/patrickclery/plyrix/v0.1.0/.env.example
cp .env.example .env
```

Edit `.env`: set `MUSIC_ROOT` (the library's real absolute path, with no symlink), `LRCLIB_DATA` and `STATE_DIR`. Then make the folders as the user plyrix runs as, which is uid 1000 unless `CONTAINER_USER` and `LRCLIB_USER` say otherwise, so Docker doesn't make them as root. Compose reads `.env` here and prints the three paths as it will use them, with any quotes or ` #` comment taken off. `.env` is compose's file, not a shell script, so no line of it runs:

```sh
docker compose config --environment |
  sed -n -e 's/^MUSIC_ROOT=//p' -e 's/^LRCLIB_DATA=//p' -e 's/^STATE_DIR=//p' |
  while IFS= read -r d; do mkdir -p "$d"; done
mkdir -p config/plyrix
```

The first `up -d` builds LRCLIB, then downloads and loads the dump. It prints nothing for hours and looks hung. Follow it with `docker compose logs -f lrclib-setup` in a second terminal. Its last step before loading, SQLite's quick_check, reads the whole database and can take most of a day on hard disks; `LRCLIB_QUICK_CHECK=0` in `.env` skips it (see [Update variables](#update-variables)). Closing the terminal doesn't stop the download, and running `docker compose up -d` again picks up the wait. Later starts return in seconds, as the setup sees the database and exits.

```sh
docker compose up -d
```

`docker compose ps` shows `lrclib` as `(healthy)` once its search index is built, which can take hours after a first load. The setup keeps the dump's download, the size of the download row in Disk space, in the `dl` folder inside `LRCLIB_DATA`, and nothing deletes it later. Once `lrclib` is healthy, delete it to free that space: `rm "$(docker compose config --environment | sed -n 's/^LRCLIB_DATA=//p')"/dl/lrclib-db-dump-*.sqlite3.gz`. Then run the whole library once now, instead of waiting for the daily run:

```sh
docker compose run --rm plyrix run
```

`plyrix-watch` gets lyrics for music as it lands, and `plyrix-cron` runs daily (`CRON_SCHEDULE`). Plex is optional: put `plex_url` and the section in `config/plyrix/config.toml`, the token in a file readable by uid 1000, and `PLEX_TOKEN_FILE=/path/to/that/file` in `.env`. Never put the token itself in `.env`. To update the dump later, see Keeping LRCLIB current.

### LRCLIB

plyrix needs a local [LRCLIB](https://github.com/tranxuanthang/lrclib) loaded with the official dump, and never bundles or mirrors the dump. The lyrics come from LRCLIB and its contributors.

These steps are for an install without the Quickstart's compose file, such as a package install, and run from a checkout of this repo: `git clone https://github.com/patrickclery/plyrix.git`, then `cd plyrix`.

1. Pick a folder for LRCLIB's data on a disk with room, and make it as the user that will own it, for example `mkdir /srv/lrclib`.
2. Build LRCLIB at the pinned upstream commit `e1d863afc430392c8b2f97bea72139292d498432`. This builds from source and pulls no LRCLIB image.
3. Run `scripts/lrclib-setup.sh` with no argument. It finds the newest Classic dump the pinned LRCLIB can serve (the newest Full one with `LRCLIB_DUMP_VARIANT=full`) in the listing that LRCLIB's db-dumps page, https://lrclib.net/db-dumps, reads, trying up to three dumps, newest first, and saying when it passes over a newer one, then checks the folder and its free space with `plyrix doctor --lrclib-data` using that dump's exact sizes, then downloads, checks and loads the dump, starts LRCLIB and waits until its search index is ready, which can take hours. Give it a dump's file name as its one argument to load that dump instead.
4. When plyrix is configured, setup records the loaded dump in plyrix's state, and runs use it with no setting. Otherwise run `plyrix lrclib-record NAME --status live` once plyrix is configured, and until then set `dump_id` to that name, with `PLYRIX_DUMP_ID` or in the config file. A dump recorded live wins over a `dump_id` set with `PLYRIX_DUMP_ID` or in the config file, so an update's new dump is used even with `dump_id` still set, and the run warns once that it ignored it. Only `--dump-id` on the command line overrides the live record, for one run. To keep the dump current from then on, see Keeping LRCLIB current.

```sh
export LRCLIB_DATA=/srv/lrclib
MUSIC_ROOT=/nonexistent STATE_DIR=/nonexistent docker compose build lrclib
PLYRIX="uv run plyrix" scripts/lrclib-setup.sh
```

Run these from the checkout. Compose checks every service's variables for any command, and only plyrix's own container uses `MUSIC_ROOT` and `STATE_DIR`, so placeholders do for building LRCLIB. The script supplies the same placeholders when it builds, stops and starts LRCLIB, and checks that compose can read the file before it downloads anything. It runs `docker compose build lrclib` before the download, which is quick once the image exists, and starts LRCLIB after the swap with `--no-build`, so that start can't fail on reaching GitHub with the new database in place. If LRCLIB doesn't start, the script says so and prints the command to start it. LRCLIB then answers at `http://localhost:3300/api` on this host only. Only the first start builds the search index; after a stop and restart LRCLIB reuses it, and search answered again within a minute on the clean install. A download that breaks part way, on a dropped connection, a stream error, a timeout or a server error, is retried with a growing wait and resumes from the bytes already on disk; by default the script gives up after 10 attempts in a row that add nothing (`LRCLIB_DOWNLOAD_RETRIES`, with `LRCLIB_RETRY_SECONDS` for the first wait). A partial download is never deleted: one that can't be finished is kept, and running the script again resumes it. If the server answers a fresh range request with the whole file, it can't resume, so the script stops, keeps the partial and prints the command to delete it and start from zero. A finished download must match the server's size and pass `gzip -t`; one that is full size but corrupt is deleted, and nothing that fails a check ever replaces a working database. The script keeps the download and prints how to delete it.

| Variable | Meaning | Default |
|---|---|---|
| `LRCLIB_DATA` | LRCLIB's data folder, mounted at `/data` | required |
| `LRCLIB_USER` | `uid:gid` LRCLIB runs as, which should own `LRCLIB_DATA` | `1000:1000` |
| `LRCLIB_PORT` | The loopback port LRCLIB is published on | `3300` |
| `PLYRIX` | The command the script runs doctor with | `plyrix` |
| `LRCLIB_READY_TIMEOUT` | Seconds the script waits for the search index | `43200` |
| `LRCLIB_POLL_SECONDS` | Seconds between its checks | `30` |
| `LRCLIB_DUMP_BASE` | Where the dump is fetched from, for tests | `https://db-dumps.lrclib.net` |
| `LRCLIB_DUMP_VARIANT` | Which of LRCLIB's two dump editions to load, `classic` or `full`; a setup loads Classic when it is unset or empty | unset |

### Package

Install the released package from PyPI:

```sh
uv tool install plyrix
```

`pipx install plyrix` works as well. Neither installs uv or pipx; see uv's install docs at https://docs.astral.sh/uv/getting-started/installation/. The clean-machine test covered the container path only, not this one. To build the package from a checkout instead, and install the file:

```sh
uv build
uv tool install dist/plyrix-0.1.0-py3-none-any.whl
```

`pipx install dist/plyrix-0.1.0-py3-none-any.whl` works as well. LRCLIB still runs separately, as above.

To run it on a schedule, copy the two example units from `examples/systemd/` to `~/.config/systemd/user/`, and enable the timer:

```sh
cp examples/systemd/plyrix.service examples/systemd/plyrix.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now plyrix.timer
```

The service runs `plyrix run` at idle IO priority, then `plyrix plex-refresh` after every run, successful or not. The timer runs it daily at 03:00, and catches up at the next boot after a missed run. Settings come from plyrix's config file or `PLYRIX_` variables. For the Plex token, a system unit can pass a file with `LoadCredential=plyrix_plex_token:PATH`, which plyrix reads from systemd's credentials directory. Otherwise the token comes from `PLYRIX_PLEX_TOKEN` or the config file, kept private with `chmod 600`.

### Container

The Quickstart above runs the released image. This section builds plyrix from a checkout of this repo instead, for a change you made or a host that can't reach the registry. Install Docker with Docker's own steps, https://docs.docker.com/engine/install/, and run these commands as a user in the `docker` group, or with rootless Docker.

The released plyrix image is `ghcr.io/patrickclery/plyrix:0.1.0`, for `linux/amd64` and `linux/arm64`. `compose.yaml` runs it, and pulls it only when the host doesn't have it. To build plyrix from this checkout, add `-f compose.build.yaml` to each compose command, as `docker compose -f compose.yaml -f compose.build.yaml`. LRCLIB's image is always built locally from the pinned commit and published nowhere. Building needs room in Docker's own storage, see Disk space.

`compose.yaml` has five services:

- `lrclib-setup` loads LRCLIB's newest dump into `LRCLIB_DATA` on the first `up -d`, and exits at once on every later one. It never sees the music library.
- `lrclib` is the LRCLIB server, built from the pinned commit and started once the setup has finished.
- `plyrix-watch` runs `plyrix watch`, for lyrics as music lands.
- `plyrix-cron` runs cron mode, the daily `plyrix run` and then `plyrix plex-refresh`.
- `plyrix` is the command line, for `docker compose run`. `up` never starts it.

Copy `.env.example` to `.env` and set these variables there:

| Variable | Meaning | Default |
|---|---|---|
| `MUSIC_ROOT` | The library's real absolute path, with no symlink in it. plyrix records real paths, so the container sees the library at the same path as the host. | required |
| `STATE_DIR` | plyrix's state folder. Make it first, owned by the container's user. | required |
| `LRCLIB_DATA` | LRCLIB's data folder, as above. plyrix sees it read-only, so `doctor` can check its disk. | required |
| `CONTAINER_USER` | `uid:gid` plyrix runs as. Use a `STATE_DIR` that uid owns. | `1000:1000` |
| `LRCLIB_USER` | `uid:gid` LRCLIB and its setup run as. Keep it the same uid as `CONTAINER_USER`, as the setup writes plyrix's state database as this user. | `1000:1000` |
| `CRON_SCHEDULE` | When cron mode runs, as a cron expression | `@daily` |
| `PLEX_TOKEN_FILE` | The file holding the Plex token. There is no default file: unset means no Plex. | unset |

The library must already exist at `MUSIC_ROOT`, writable by uid 1000, or by the uid in `CONTAINER_USER`, as plyrix writes sidecars beside the tracks; make it and the other folders first, as in the Quickstart. Put plyrix's settings, such as the Plex URL and section, in `config/plyrix/config.toml` in the checkout. Keep the Plex token in a file of its own and point `PLEX_TOKEN_FILE` at it, never at the environment or `.env`. Compose mounts that file as it is on the host, so it must be readable by uid 1000, or by the uid in `CONTAINER_USER`, for example owned by that uid with mode `0400`. The library is mounted writable, because sidecars sit beside the tracks. The code that reads audio cannot write, and the only writer creates `.lrc` and `.txt` files; the write tripwire guards the mount.

```sh
docker compose -f compose.yaml -f compose.build.yaml up -d
docker compose -f compose.yaml -f compose.build.yaml run --rm plyrix doctor
docker compose -f compose.yaml -f compose.build.yaml run --rm plyrix run
```

`docker compose run --rm plyrix run` runs once. Because LRCLIB's service sets `pull_policy: build`, every `up` rebuilds its image, and the build fetches its pinned source from GitHub; `docker compose up -d --no-build` starts the images already built without that. plyrix's image is pulled once, when the host doesn't have it. Cron mode runs `plyrix run` and then `plyrix plex-refresh` on `CRON_SCHEDULE`, at idle IO priority where the filesystem honours it. In cron mode, the scheduler's "job succeeded" or "job failed" line reflects only `plex-refresh`, the last command, so read the run's counts lines in the container's log, or its `report_file`, for the run's own result. Cron mode logs "process reaping disabled, not pid 1" at start, which is harmless: tini is pid 1 and reaps. Through compose, doctor's `--lrclib-data` check says the folder can't be written from here, because plyrix sees LRCLIB's data read-only; that line is expected. The LRCLIB update script runs on the host, not in this cron, as it stops and starts LRCLIB; see Keeping LRCLIB current.

## Run

plyrix needs a local copy of [LRCLIB](https://github.com/tranxuanthang/lrclib) that it can reach over HTTP. From a checkout, with your copied library at `/srv/music`:

```sh
uv sync
export PLYRIX_LRCLIB_URL=http://localhost:3300/api
uv run plyrix run /srv/music
```

LRCLIB has to hold a fully loaded dump. Before each run, plyrix checks that LRCLIB answers, that its search index is ready and that it holds tracks, and if not it stops with nothing recorded. It can't tell a partly loaded database from a complete one, and every track missing from a partial one would count as a miss.

The run prints counts only. Add `--verbose` to print each track's outcome and path as well, with anything outside printable ASCII escaped, so `Björk` prints as `Bj\xf6rk`. Paths are relative to the music root.

Add `--dry-run` to see what a run would do first. A dry run reads tags and asks LRCLIB as a real run does, changes nothing in the library or the state database, and prints what a real run would count. It stops with exit code 75 if another run is using the state database, and with exit code 2 if a killed run left that database mid-write, in which case do a normal run first.

### Settings

| Setting | Flag or argument | Variable | In the config file | Default |
|---|---|---|---|---|
| LRCLIB URL | `--lrclib-url` | `PLYRIX_LRCLIB_URL` | `lrclib_url` | none, required |
| Music root | `PATH` argument | `PLYRIX_MUSIC_ROOT` | `music_root` | none, required |
| Excludes | `--exclude`, repeatable | `PLYRIX_EXCLUDES`, as a JSON list | `excludes` | none |
| State database | `--state-db` | `PLYRIX_STATE_DB` | `state_db` | `$XDG_STATE_HOME/plyrix/state.db` |
| Loaded dump's filename: the flag overrides the dump recorded live, the variable and file only stand in when none is | `--dump-id` | `PLYRIX_DUMP_ID` | `dump_id` | none |
| Plain-only lyrics | `--plain` | `PLYRIX_PLAIN` | `plain` | `write` |
| Print paths | `--verbose` | `PLYRIX_VERBOSE` | `verbose` | off |
| Dry run | `--dry-run` | `PLYRIX_DRY_RUN` | `dry_run` | off |
| Retry every earlier miss after a dump update | `--full` | `PLYRIX_FULL` | `full` | off |
| Load limit, in tracks per second | `--max-rate` | `PLYRIX_MAX_RATE` | `max_rate` | no limit |
| How sidecars are created | `--sidecar-method` | `PLYRIX_SIDECAR_METHOD` | `sidecar_method` | `auto` |
| JSON report | `--report` | `PLYRIX_REPORT_FILE` | `report_file` | none |
| Plex URL | `--plex-url` | `PLYRIX_PLEX_URL` | `plex_url` | none |
| Plex library section | `--plex-section` | `PLYRIX_PLEX_SECTION` | `plex_section` | none |
| Plex token | none, on purpose | `PLYRIX_PLEX_TOKEN`, or a secret file `plyrix_plex_token` | `plex_token` | none |
| Music root as Plex sees it | `--plex-music-root` | `PLYRIX_PLEX_MUSIC_ROOT` | `plex_music_root` | the music root |
| Pause between album refreshes, in seconds | `--plex-pace` | `PLYRIX_PLEX_PACE` | `plex_pace` | `1` |
| Lidarr path map | none | `PLYRIX_LIDARR_PATH_MAP`, as a JSON list | `lidarr_path_map` | none |
| Lidarr spool folder | none | `PLYRIX_LIDARR_SPOOL` | `lidarr_spool` | `lidarr-spool` beside the state database |
| Lidarr hook time budget, in seconds | none | `PLYRIX_LIDARR_BUDGET` | `lidarr_budget` | `60` |
| How long an audio file must go unchanged before a run reads it, in seconds; 0 turns the check off | none | `PLYRIX_WATCH_SETTLE` | `watch_settle` | `10` |
| Longest a folder that keeps changing waits before it is queued, in seconds | none | `PLYRIX_WATCH_MAX_WAIT` | `watch_max_wait` | `600` |
| How the watcher hears changes: `auto` also scans on network and FUSE filesystems, `inotify` trusts file events, `poll` always also scans | none | `PLYRIX_WATCH_MODE` | `watch_mode` | `auto` |
| Seconds between the watcher's folder scans when it scans | none | `PLYRIX_WATCH_POLL_INTERVAL` | `watch_poll_interval` | `60` |
| Seconds between the watcher's audits of folder times in inotify mode | none | `PLYRIX_WATCH_AUDIT_INTERVAL` | `watch_audit_interval` | `3600` |
| Seconds a drain the watcher started, the Plex retry included, may run before it is stopped | none | `PLYRIX_WATCH_DRAIN_TIMEOUT` | `watch_drain_timeout` | `3600` |

A flag beats a variable, a variable beats a secret file, and a secret file beats the config file. An unknown `PLYRIX_` variable gets a warning, and a mistake in a setting stops the run with exit code 2.

- **LRCLIB URL:** it has to be your own server. plyrix refuses `lrclib.net` and its subdomains, and never falls back to an online source. This is a check on the name, so it can't see a DNS alias or an IP address for the public server.
- **Run path:** with no music root configured, `PATH` becomes the root. With one configured, `PATH` has to be inside it and limits the run to that folder, so `PLYRIX_MUSIC_ROOT=/srv/music uv run plyrix run /srv/music/Album` runs one album. A `PATH` outside the root is refused. With a music root configured, `--path DIR`, repeatable, limits the run to those folders instead, for example `uv run plyrix run --path /srv/music/A --path /srv/music/B`. It can't be combined with `PATH`, and a folder outside the root is refused.
- **Lidarr path map:** only `plyrix lidarr-hook` uses it. Each entry is `FROM=TO`: a folder as Lidarr sees it, then the same folder as plyrix sees it, for example `PLYRIX_LIDARR_PATH_MAP='["/music=/srv/music"]'`. The longest matching `FROM` wins, matched on whole folder names, so `/music` doesn't match `/music2`. Every `TO` has to be inside the music root.
- **Lidarr spool folder:** where `plyrix lidarr-hook` queues an album it couldn't finish, one file per album, for `plyrix drain`. It has to be outside the library, like the state database, and can't be the state database's folder or a folder above it, as Lidarr can write it.
- **Lidarr hook time budget:** it bounds how long one Lidarr import waits on plyrix. Lidarr runs the hook inside its import and waits for it, so when the budget runs out the rest of the album is queued. It has to be a number above zero.
- **Excludes:** patterns are relative to the music root and case-sensitive, for example `PLYRIX_EXCLUDES='["Podcasts/*"]'`. A pattern that matches a folder leaves out everything in it, and `*` also matches `/`. A pattern that could never match is refused: an empty one, or one with an absolute path or a `.`, `..` or empty segment.
- **State database:** it has to be outside the library, and a path inside it is refused. It belongs on a local fast disk, since a commit there cost about 96 ms on the tested ZFS pool.
- **Dump id:** name the LRCLIB dump you loaded, ideally by its filename, up to 255 characters on one line. A track with no match, plain lyrics only or marked instrumental is then asked about again only when the dump, its tags or plyrix's matching changes. With no id, plyrix can't tell whether the dump changed, so it warns and asks about those tracks on every run.
- **Plain-only lyrics:** `write` puts them in a `.txt`, and `skip` writes nothing and records the track, which comes due again when the setting goes back to `write`. A `.lrc` with no timestamps shows nothing in Plex, so plain text is never written as one.
- **Load limit:** it caps the tracks per second that read tags or ask LRCLIB, for a run that shares a disk or a server, and `0.5` means one track every two seconds. A track with nothing to do costs no wait, so a re-run over a settled library stays fast. The limit covers tracks, not requests, as one track can make several requests to LRCLIB. It has to be above zero, and anything below `0.000001` is refused.
- **How sidecars are created:** `auto` gives the finished file its name with a hard link, so the name never holds anything less than complete contents. `plain` makes no hard link: it holds the name with an empty file, then renames the finished file over it. Neither ever replaces a file already at the name. The known limit of `plain` is that a kill between those two steps leaves an empty `.lrc` or `.txt` until the next run, which removes it and writes the sidecar. A mount with no hard links takes this path anyway under `auto`, so choose `plain` only for a filesystem that misbehaves with them.
- **A `.txt` already there:** one plyrix can't prove it wrote stays as it is, and a synced match still writes the `.lrc` beside it. A plain match counts as `blocked_foreign` instead. A `.txt` plyrix did write is replaced by a `.lrc` once a synced version exists, as long as the file still matches what it wrote. One it only adopted, because its text equals LRCLIB's, stays beside the `.lrc`.
- **Plex URL:** it has to be your own Plex Media Server, for example `http://localhost:32400`, and only `plyrix plex-refresh` uses it. plyrix refuses `plex.tv` and its subdomains by name, and never follows a redirect, so the token can't be carried to another host. A `*.plex.direct` address works, as it names your own server, but routers with DNS-rebinding protection often block `plex.direct` names, so use the server's LAN address then.
- **Plex library section:** the key of your music library in Plex, for example `1`.
- **Plex token:** it has no flag, because command-line arguments are visible in the process list. It comes from `PLYRIX_PLEX_TOKEN`, from a file named `plyrix_plex_token` in `/run/secrets` or in systemd's credentials directory, or from the config file. An empty value counts as unset.
- **Music root as Plex sees it:** set it when Plex sees the library under another path, such as inside a container. It has to be absolute.
- **JSON report:** see [Reading the counts](#reading-the-counts). It has to be outside the library, and a path inside it is refused.
- **Relative paths:** a path from a variable or the config file can start with `~` but must otherwise be absolute, so the same setting means the same place whichever folder plyrix runs from. Only `PATH`, `--state-db` and `--report` can be relative.
- **Config file:** TOML, read from `$XDG_CONFIG_HOME/plyrix/config.toml`, or from the file you name with `--config`. TOML can't hold a path that isn't valid UTF-8, so give such a path through a variable or as `PATH`.

```toml
music_root = "/srv/music"
lrclib_url = "http://localhost:3300/api"
excludes = ["Podcasts/*"]
```

### Reading the counts

A run prints one `name=value` line per count. Neither the counts nor the report ever hold lyric text.

| Group | Counts | What they say |
|---|---|---|
| Coverage | `synced`, `plain`, `plain_skipped`, `instrumental`, `no_match`, `blocked_foreign`, `untagged` | What each track has. A re-run still reports these. `plain_skipped` is plain lyrics left out by `--plain skip`, and `blocked_foreign` is a file plyrix can't prove it wrote holding the name it needs. |
| Problems | `unavailable`, `unreadable`, `read_failed`, `folder_unreadable`, `fs_no_atomic_publish`, `stem_collision`, `symlink`, `too_long`, `write_failed` | What stopped a track or a folder being looked at. Each walked item adds one to exactly one coverage, problem or waiting count. `write_failed` also counts an old-name lyric file plyrix could not remove. |
| Waiting | `settling` | Audio changed within `watch_settle` seconds, left for a later run with nothing recorded. It is not a problem and does not change the exit code. |
| Actions | `written_lrc`, `written_txt`, `upgraded`, `adopted`, `lrc_stale`, `skipped_unchanged`, `looked_up`, `lrc_few_lines`, `lrc_low_coverage`, `owner_not_matched`, `removed_orphan`, `orphan_left_edited`, `matched_fallback` | What this run did. `upgraded` is a `.txt` replaced by a `.lrc`, `adopted` is an existing sidecar plyrix now tracks and never replaces, and `lrc_stale` is a `.lrc` that no longer fits its track. The last two flag a `.lrc` that was written but has few timed lines, or whose timing stops well before the track ends. `owner_not_matched` counts lyric files that were written but could not be given the audio's owner, group or permissions. A different user usually explains it: run plyrix as the library's user or give it the library's group. A filesystem that refuses permission changes explains it too. `removed_orphan` is a lyric file plyrix wrote under a name no audio file in its folder has any more, as after a rename, now removed. `orphan_left_edited` is one that changed since plyrix wrote it, so it was left and plyrix no longer tracks it. `matched_fallback` is a track matched to an LRCLIB row whose title differs only in its qualifiers, such as a remaster, within the same duration tolerance; `plyrix explain` shows it. |
| Reasons | `no_match_not_found`, `no_match_rejected`, `no_match_doubtful_artist`, `no_match_doubtful_title`, `no_match_doubtful_duration`, `no_match_doubtful_version`, `no_match_timing_rejected`, `no_match_user_rejected` | Why a track has no match. These add up to `no_match`. A `doubtful` reason means LRCLIB answered, but that field didn't agree with the track's tags. `user_rejected` means you rejected the only rows that matched (`plyrix reject`). |

A file whose writer pauses for longer than `watch_settle` can be read while it is still partial. It is never left as a miss: plyrix records it against the file's size and time, and a record of a partial file is replaced when the file changes and is read again.

`--report FILE` writes the same counts to a JSON file, for a scheduler to read:

```json
{
  "report_version": 1,
  "plyrix_version": "0.1.0",
  "dry_run": false,
  "dump_id": "",
  "started_at": "2026-11-05T03:00:00+00:00",
  "finished_at": "2026-11-05T04:00:00+00:00",
  "end_reason": "finished",
  "counts": {"synced": 0}
}
```

It holds no paths or tags. `counts` holds every count above, and `end_reason` is `finished` or `lrclib_unavailable`. It is written when a run finishes or stops on LRCLIB, with zero counts if the check before the run stopped it, and a dry run writes one too. A run that couldn't start, such as one with a wrong setting or an empty library, writes none. The file is replaced whole, so a reader never sees part of one.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | The run finished, no write, file read or LRCLIB lookup failed, and every folder could be listed. Tracks with no lyrics, a corrupt file or a sidecar that isn't plyrix's are still counted. |
| 1 | The check before the run found LRCLIB down, still rebuilding its search index or empty, so nothing was recorded. Or the run stopped early, after 5 failed LRCLIB lookups with no successful search between them. |
| 2 | A setting or the state database is wrong, or the library is missing, empty or holds no audio files. |
| 3 | The run finished, but `write_failed`, `fs_no_atomic_publish`, `unavailable`, `read_failed` or `folder_unreadable` is above zero, or the report file couldn't be written. `fs_no_atomic_publish` means the filesystem refused to publish a sidecar atomically, and `read_failed` means permissions or I/O stopped plyrix reading a file. The next run tries those again. |
| 70 | The write tripwire stopped the run. |
| 75 | Another plyrix run is using the state database. |

### Doctor

`plyrix doctor` checks a setup before a run, with the same settings and flags, and changes nothing. It prints one line per check, starting with `ok`, `warning` or `problem`:

- the config loads
- `music_root` exists and this user can write in it
- the state database is on a local disk, not a network or FUSE filesystem, where SQLite's locking can fail, tmpfs, which a reboot empties, or a container's overlay layer, which is lost with the container
- the mount type of `music_root`, and whether file events arrive there or `plyrix watch` will also scan its folders on a timer
- the folder count under `music_root` against `fs.inotify.max_user_watches`: a warning from half of it, since other programs of the same user share it, and past nine tenths `plyrix watch` only scans
- whether the queue folder can be written (`lidarr_spool`)
- how old the watcher's heartbeat is, when a watcher has run
- LRCLIB answers, its search index is ready and it holds tracks
- when `plex_url` is set, the server answers, `plex_section` is a music library, and one of its folders matches `plex_music_root`

```sh
uv run plyrix doctor
```

Plex answers many requests without checking the token, so a token can only be proved by a refresh. doctor reports the server as answering, with its token not checked, and the first `plex-refresh` names `plex_token` if Plex refuses it. A server that doesn't answer is only a warning, as Plex is optional for a run. Lines name settings, never their values, so doctor's output never holds `plex_url` or the token.

`plyrix doctor --lrclib-data DIR` checks only LRCLIB's data folder, and needs no settings: that it exists, whether it can be written from here, its filesystem, and whether a first dump load fits. The edition decides what a first load needs. A first load of the Classic dump needs about 190 GB, the 183.4 GB peak measured 2026-12-20 on one install, rounded up, with the download kept until LRCLIB is ready; ZFS with lz4 and `recordsize=16K` held that peak in 111.9 GB on disk. A first load of the Full dump needs about 490 GB, the 489.6 GB peak measured 2026-12-15 on one install, rounded up, with the download kept until LRCLIB is ready; ZFS with lz4 held that peak in 210.5 GB on disk. The name given to `--dump` decides the edition, and `--variant classic` or `--variant full` picks it when no `--dump` names one, Classic by default. What is already downloaded in `DIR/dl` of the dump named by `--dump NAME` comes off that need, counting for no more than about 33 GB of a Classic dump or about 78 GB of a Full one. Without `--dump`, nothing downloaded counts. The LRCLIB setup script runs this with its dump's name before it downloads anything.

### Doctor exit codes

| Code | Meaning |
|---|---|
| 0 | Every check passed or only warned. |
| 1 | LRCLIB is down, still building its search index or empty, or `--lrclib-data` found too little free space. |
| 2 | A setting is wrong, `music_root` is missing or can't be written, `plex_section` isn't a music library, or the `--lrclib-data` folder is missing. This wins over 1. |

## Watching for new music

`plyrix watch` runs until you stop it, and gets lyrics for music as it lands in `music_root`, with no manual run. From a checkout it is `uv run plyrix watch`. With the compose file it is the `plyrix-watch` service, which `docker compose up -d` starts. Its health check runs `plyrix health`, and `docker compose ps` shows it as `(healthy)`. Ctrl-C, SIGTERM or SIGHUP stops it cleanly. It reads the same settings as `plyrix run`, and exits with code 2 under `dry_run`, or when `music_root` is not a folder.

### What it does

- It watches `music_root` for audio files and folders arriving by any route: a copy, a move, a hard link, or another program or container writing them.
- It waits until a folder has had no change for `watch_settle` seconds (`PLYRIX_WATCH_SETTLE`, default `10`). A folder that never goes quiet is queued after `watch_max_wait` seconds (`PLYRIX_WATCH_MAX_WAIT`, default `600`). `plyrix watch` refuses, with exit code 2, a `watch_settle` below 1 second (a `plyrix run` still takes 0 to turn the young-file check off) and a `watch_max_wait` shorter than `watch_settle`.
- It queues the folder in the spool the Lidarr hook uses, then runs `plyrix drain` itself, one at a time. Lyric files appear within about a minute of an album settling.
- When it starts again after being stopped, it queues albums that arrived meanwhile, found by folder times from 10 minutes before it last confirmed it was watching (or `watch_max_wait`, if longer). The same scan runs after the watch itself restarts, for instance on a file name that is not valid UTF-8.
- With `watch_mode` set to `poll` (`PLYRIX_WATCH_MODE`), it also scans folder times every `watch_poll_interval` seconds (`PLYRIX_WATCH_POLL_INTERVAL`, default `60`), so albums are queued on a mount that delivers no file events. Each scan reaches back 2 minutes, or two intervals if longer, before the last one started, and `plyrix health` names the mode `poll`. A folder the scan has already queued is not queued again, and neither is one where only plyrix's own `.lrc` and `.txt` files appeared beside audio already there. In `auto` mode, the default, the watcher picks `poll` itself when `music_root` is on a network or FUSE filesystem, and says so once at start. `inotify` set by hand never scans.
- When Plex is configured and a drain wrote lyrics for an album Plex has not listed yet, the watcher asks Plex to refresh again at 20 seconds, 1 minute and 5 minutes after that drain, then every 5 minutes for up to an hour, until Plex has it. Each retry is a `plyrix drain` run with a hidden flag, one child at a time, after any queued drain. The scheduled `plex-refresh` covers anything later.
- It never writes in the library itself. The drain it starts does the writing, as it does for Lidarr.
- The daily full run (`CRON_SCHEDULE`, default `@daily`, or the systemd timer) is the safety net, and it picks up anything the watcher missed.

### What counts as an arrival

- Audio files with the suffixes plyrix reads, and folders. Each folder that directly holds audio is its own album, so `Disc 1` and `Disc 2` are queued apart.
- Hidden system folders (`.Trash*`, `.stfolder`, `.stversions`, `.AppleDouble`, `.git`, `.svn`, `.thumbnails`, `.sync`), hidden files, `@eaDir`, `#recycle` and anything the `excludes` setting matches are ignored. Other folders whose names start with a dot, such as `...And Justice for All`, arrive like any other.
- Lyric files and plyrix's own temp files never trigger it.
- A tree with more than 200 audio folders moved in at once is queued as one whole-folder run.
- A change only to owners, permissions, access times or extended attributes (`chown`, `chmod`, `touch -a`) never queues an album, however many folders it touches. A file added, removed or renamed in a folder, or an audio file or folder whose modification time moved, does.
- A burst of more than 200 folders changing within 10 minutes (a bulk `chown` or `chmod`) pauses queuing. Once changes stop for a minute, the watcher scans folder times and queues only the folders that gained or lost files, or one whole-library run when there are more than 200.

### Output

It is quiet. One line per drain that finished an album or wrote a lyric file says how many albums were drained and how many lyric files were written. Problems go to stderr, including the one line that says queuing is paused for a burst of more than 200 changed folders. `verbose` (`PLYRIX_VERBOSE`) adds a watching line and one `queued` line per folder.

With Plex configured, each drain refreshes Plex once, as described under [Plex and the hook](#plex-and-the-hook).

A drain or Plex retry that runs longer than `watch_drain_timeout` seconds (`PLYRIX_WATCH_DRAIN_TIMEOUT`, default `3600`) is stopped, with one line on stderr naming the setting. Its albums stay queued, and the next drain starts after the same wait as for a drain that made no progress.

### Health check

`plyrix health` reads the file the watcher rewrites about every 30 seconds, `watch-health.json` beside the state database, and prints one line such as `ok mode=inotify heartbeat=12s queue=0 watch_missed=0`.

It is healthy when the heartbeat is under 2 minutes old and the watcher has not stopped. In `inotify` mode the watcher also audits folder times every `watch_audit_interval` seconds (`PLYRIX_WATCH_AUDIT_INTERVAL`, default `3600`) and counts in `watch_missed` each changed folder that no file event reached; those folders are queued anyway. A non-zero count in the last audit makes `plyrix health` unhealthy, and the line suggests setting `watch_mode` (`PLYRIX_WATCH_MODE`) to `poll` if it repeats. The `poll` and `degraded` modes scan folder times anyway, so they run no audit and ignore the count. `mode` names how the watcher hears changes: `inotify` (file events, with an hourly audit), `poll` (file events where they arrive, plus the folder scan) or `degraded` (the folder scan only); all three are healthy. An unhealthy line starts with `unhealthy` and ends with the reason in brackets. The file holds times and counts only, never a path, tag or lyric text, so the line is safe to keep in a log.

```sh
uv run plyrix health
```

### Health exit codes

| Code | Meaning |
|---|---|
| 0 | The watcher wrote its heartbeat under 2 minutes ago and has not stopped. |
| 1 | The watcher is not healthy, there is no health file, the file can't be read or isn't one plyrix wrote, or the settings do not load. |

It never exits 2, which Docker reserves in a healthcheck.

### Limits

- Tracks copied with their old times into an album folder that already existed (with `rsync -a`, or `cp -a` into that folder) while the watcher was stopped may not look changed, and the daily run picks them up. A whole album copied that way into an artist folder is found.
- On its first start the watcher has no earlier watch to catch up from, so it says to run `plyrix run` once and queues nothing older.
- Writing lyric files changes an album folder's time, so after a restart the albums plyrix gave lyrics since its last full scan are queued once more, and their drain writes nothing.
- Audio directly in `music_root` makes the drain walk the whole library.
- While another plyrix run holds the state database, queued albums wait, with retries backing off to 5 minutes. An album queued in that time waits at most 30 seconds more.
- A download that pauses for longer than `watch_settle` can be read while it is still partial. It is never left as a miss: when the file changes, the watcher queues its folder again, and a record of a partial file is replaced when the file changes and is read again.
- An album whose files keep changing is retried `watch_settle` seconds after each drain at first. After three tries in a row that find it still changing, retries back off from 30 seconds to every 5 minutes. Its queue entry is kept until the files settle, a drain finishes an album, or a new album arrives.
- On NFS, SMB and FUSE filesystems such as mergerfs and unRAID's user shares, file events may not arrive, so in `auto` mode the watcher also scans folder times every `watch_poll_interval` seconds, and a change made from another machine shows up after the next scan. The daily run is the safety net.
- When the folder count under `music_root` passes nine tenths of `fs.inotify.max_user_watches`, or the watch can't add its watches, the watcher says so once and only scans; raise the limit with `sysctl` and restart it. `plyrix doctor` warns from half, since other programs of the same user share the limit.
- After a change too big to list folder by folder (more than 200 album folders at once) drains, the next folder scan can queue the albums it gave lyrics once more, and that drain writes nothing.
- A tag edit that puts the file's old modification time back, which some taggers can be set to do, does not look like a change to the watcher, and the daily run picks it up.
- The watcher cannot tell when a change happened, only when it read it. After it has been busy for more than a second (scanning folders, for example), it judges what it reads next from when it became busy, so a permissions change read then can queue an album that changed during that time, and that drain writes nothing.
- Two watchers on one state folder are not supported: both would queue, and both would write the one health file.
- A `lidarr_path_map` entry whose FROM folder contains `music_root` would remap the watcher's paths too.

## Keeping LRCLIB current

LRCLIB publishes whole dumps at irregular times, in two editions, and no diff between them. The dump of 2026-12-12 was 33.9 GB as Classic (read 2026-12-20) and 78.8 GB as Full (measured 2026-12-15). `scripts/lrclib-update.sh` keeps a local LRCLIB on the newest dump of its edition. Each run checks the listing LRCLIB's own db-dumps page reads, which is one small request. Only when that names a dump newer than the one LRCLIB serves does it read the first 64 KB of that dump, to check its SQLite version and its exact decompressed size. Only then does it:

1. check the room with `plyrix doctor`;
2. download the dump with resume, as the setup script does;
3. decompress it beside the live database, which LRCLIB keeps serving;
4. verify it read-only with `plyrix lrclib-verify`;
5. record what changed with `plyrix lrclib-diff`, as ids and hashes;
6. swap it in, journaled, wait for LRCLIB, and record the dump live with `plyrix lrclib-record`.

A check with no newer dump costs that one request and downloads nothing.

With `LRCLIB_DUMP_VARIANT` unset, an update stays on the edition LRCLIB serves, Classic or Full. Set to `classic` or `full`, it makes the next update load the newest dump of that edition, also one with the same date as the live dump, but never an older one. A switch downloads a whole dump.

### Scheduling the update

The schedule belongs to the host, because the script stops and starts LRCLIB with the host user's own compose rights and renames LRCLIB's files. plyrix itself starts and stops nothing, and no container gets Docker's socket. Copy `examples/systemd/plyrix-lrclib-update.service` and `examples/systemd/plyrix-lrclib-update.timer` to `~/.config/systemd/user/`, set the service's Environment lines, and run `systemctl --user enable --now plyrix-lrclib-update.timer`. The timer runs weekly, early on Monday. A cron line does the same:

```sh
@weekly cd /srv/src/plyrix && LRCLIB_DATA=/srv/lrclib LRCLIB_FOLLOW_UP=1 scripts/lrclib-update.sh
```

To check more or less often, change `@weekly` in the cron line, or run `systemctl --user edit plyrix-lrclib-update.timer` and add:

```ini
[Timer]
OnCalendar=
OnCalendar=monthly
```

The empty line clears the weekly schedule, and the next one is yours. To check now, without waiting for the schedule, run `systemctl --user start --no-block plyrix-lrclib-update.service`, or run the script by hand with the variables from your cron line. When there is a newer dump, that loads it too.

With the container, set `PLYRIX="docker compose -f /srv/src/plyrix/compose.yaml run --rm --no-deps plyrix"`, with `MUSIC_ROOT` and `STATE_DIR` set as for compose. `--no-deps` matters, as LRCLIB is down for part of a swap.

For the Quickstart's one-file install, run the script from a checkout of the same version, and point it at the install's folder with `LRCLIB_COMPOSE_DIR`. The script then stops and starts LRCLIB with that folder's `compose.yaml` and `.env`, so LRCLIB keeps that install's `LRCLIB_DATA`, `LRCLIB_USER`, `LRCLIB_PORT` and pin; without it, the checkout's file would recreate LRCLIB with the checkout's defaults. Before it changes anything, the script reads those three from the `.env` as compose does, and waits for LRCLIB on that `LRCLIB_PORT`. `LRCLIB_DATA` must name the same folder as that `.env`, and `LRCLIB_USER` or `LRCLIB_PORT`, if set for the script, must match it; otherwise the script exits 2 with nothing changed. With the install in `/srv/plyrix`:

```sh
@weekly cd /srv/src/plyrix && LRCLIB_COMPOSE_DIR=/srv/plyrix LRCLIB_DATA=/srv/lrclib PLYRIX="docker compose --project-directory /srv/plyrix run --rm --no-deps plyrix" scripts/lrclib-update.sh
```

While the script swaps the database in, or puts the old one back, it has LRCLIB stopped and renames its files. A `docker compose up -d` in the install's folder in that time fails: `lrclib-setup` exits 75, so compose doesn't start LRCLIB on files that are moving. Run `docker compose up -d` again once the script has started LRCLIB. When it puts the old database back, that is once it says the update was rolled back: it waits for LRCLIB's search index first, and `up -d` fails until then, although LRCLIB is already up. At any other time during an update, `lrclib-setup` exits 0 and `up -d` works as usual.

"Never touches the music library" holds for the update steps: none of them opens a file in the library. The follow-up below, when it is on, is plyrix's normal scan, under the same write tripwire as any run.

### When something goes wrong

| What | What happens |
|---|---|
| Not enough room for the download, the decompressed database and its search index | doctor stops the update before anything is fetched |
| A dump too new for the pinned LRCLIB build, whose `user_version` is outside 1 to 8 | Refused before the download. Move the LRCLIB pin in `compose.yaml` to load it. |
| A staged database that fails its checks: tables, columns, the index the diff reads, or SQLite's quick_check | Refused, deleted, and LRCLIB is never stopped |
| LRCLIB doesn't stop | Nothing changes |
| LRCLIB doesn't start, or doesn't answer `/api/get` or search in time | Rolled back: the old database, its WAL and its search index are put back, and LRCLIB is started on them |
| The script is killed, or the host reboots, part way | The next run finishes or undoes the swap first, from its journal. A staged database left from before the swap began is removed first, so it doesn't hold the space the next update needs |

A refused or rolled back dump isn't tried again by itself; `LRCLIB_UPDATE_RETRY=1` tries it once more. Its download is kept, so a retry needs no second download. Two updates never overlap, and the setup script takes the same lock.

### Update variables

These are the script's own, read from its environment. The setup script reads the same ones where they apply.

| Variable | Meaning | Default |
|---|---|---|
| `LRCLIB_DATA` | LRCLIB's data folder | required |
| `PLYRIX` | The plyrix command, configured as for a run | `plyrix` |
| `LRCLIB_DUMP_LISTING` | The dump listing; empty means the default | the one LRCLIB's db-dumps page reads |
| `LRCLIB_DUMP_BASE` | Where dumps are fetched from; empty means the default | `https://db-dumps.lrclib.net` |
| `LRCLIB_DUMP_VARIANT` | Which of LRCLIB's two dump editions to load, `classic` or `full`. A setup loads Classic when it is unset or empty. An update follows the edition of the dump LRCLIB serves when it is unset; when it is set, the next update moves to the newest dump of that edition | unset |
| `LRCLIB_STOP` | The command that stops LRCLIB | `docker compose stop lrclib` |
| `LRCLIB_START` | The command that starts LRCLIB | `docker compose up -d --no-build --no-deps lrclib` |
| `LRCLIB_COMPOSE_DIR` | A one-file install's folder, whose `compose.yaml` and `.env` the stop, start and build use | unset: the checkout's `compose.yaml` |
| `LRCLIB_CONTAINER` | `1` when the script runs in a container that compose starts before LRCLIB: no docker command runs, LRCLIB is never asked anything, and `lrclib-setup.sh` exits 0 at once when a database is in place | `0` |
| `LRCLIB_URL` | LRCLIB's API, for the readiness waits | `http://127.0.0.1:3300/api`, on `LRCLIB_PORT`, or else on the port of the `.env` compose reads: that folder's with `LRCLIB_COMPOSE_DIR`, else the checkout's |
| `LRCLIB_PORT` | The loopback port LRCLIB is published on | `3300` |
| `LRCLIB_USER` | `uid:gid` LRCLIB runs as, passed to compose | `1000:1000` |
| `LRCLIB_DOWNLOAD_RETRIES` | Download attempts in a row that add no bytes before giving up | `10` |
| `LRCLIB_RETRY_SECONDS` | The first wait between download attempts | `5` |
| `LRCLIB_READY_TIMEOUT` | Seconds to wait for the search index after a swap | `43200` |
| `LRCLIB_GET_TIMEOUT` | Seconds to wait for `/api/get` after a swap | `600` |
| `LRCLIB_POLL_SECONDS` | Seconds between readiness polls | `30` |
| `LRCLIB_QUICK_CHECK` | `1` runs SQLite's quick_check on the staged database, which reads all of it; `0` skips it, and the other checks still run. The whole verify took 9.5 hours on 2026-12-17 on one install, for the dump of 2026-12-12, at idle IO priority on hard disks under ZFS with `recordsize=16K`. During an update LRCLIB keeps serving the old database meanwhile. | `1` |
| `LRCLIB_UPDATE_RETRY` | `1` tries a refused or rolled back dump again | `0` |
| `LRCLIB_KEEP_PREVIOUS_DAYS` | Days to keep the previous database after a swap | `0`, deleted once the new dump is live |
| `LRCLIB_KEEP_DOWNLOAD` | `1` keeps the download once the new dump is live | `0` |
| `LRCLIB_STATE_WAIT` | Seconds to wait while another plyrix run holds the state database | `43200` |
| `LRCLIB_FOLLOW_UP` | `1` runs the scan and a capped Plex refresh after a new dump goes live | `0` |
| `LRCLIB_PLEX_LIMIT` | The most album refreshes that follow-up sends | `100` |

### Update exit codes

| Code | Meaning |
|---|---|
| 0 | No newer dump, or the new dump is live. |
| 1 | A check, download, verify, diff or swap failed, or the dump was refused or rolled back. |
| 2 | A setting or argument is wrong, or doctor's exit 2. |
| 3 | The new dump is live, but the follow-up run or Plex refresh didn't finish; the next scheduled run does it. |
| 75 | Another update or plyrix run was busy, so nothing was done, and the next run tries again. |

### After an update

The next `plyrix run` looks up an earlier miss or a `.txt` again only when the diff holds a record by its artist or with its title, when the track was released in or after the old dump's year, or when it was added after the old dump's date. A `.txt` that now finds synced lyrics becomes a `.lrc`. Everything else keeps its result and moves to the new dump without a lookup, since the diff shows its record didn't change, so a row's dump means the dump it is current against, not the one that first answered it. `plyrix run --full` looks up every earlier miss and `.txt` again, whatever the diff says.

The first update after upgrading plyrix looks up every earlier miss, as older ledger rows hold no keys yet. That is expected, and costs what an update cost before.

LRCLIB rebuilds its search index after a swap, which took about 10 minutes as measured on one host in 2026-11. A run in that window stops with nothing recorded, and the next one does the work.

With `LRCLIB_FOLLOW_UP=1`, as the example unit and the cron line above set, the update runs that scan itself right after a new dump goes live. It then runs `plyrix plex-refresh --limit` with `LRCLIB_PLEX_LIMIT`, even when the scan didn't finish every track, paced by `plex_pace`, and the albums over the cap wait for the next refresh. With it off, the next scheduled run and refresh do the same work; add `--limit N` to that refresh to cap a large burst.

### Integrity

The dump has no published checksum or signature. The gzip check, SQLite's quick_check, the schema and index checks and the version guard are what the script relies on instead, over TLS.

On 2026-11-15 the update, the rollback and the refusal were run end to end against the pinned LRCLIB build, with an invented database, by the opt-in gate in `tests/gates/test_lrclib_update_gate.py`.

## Servers

plyrix writes plain `.lrc` and `.txt` files beside each track. This table says which servers were tried with them, at which version and on which date. A server not tried is marked untested, with no claim either way.

| Server | Version tested | Date | Shows `.lrc` | Shows `.txt` | To notice a lyric file added later | Status |
|---|---|---|---|---|---|---|
| Plex | PMS 1.43.4.10903, with Plex Pass | 2026-11-10 to 2026-11-11 | yes, timed in Plexamp | attaches; display not tested | an album metadata refresh, which `plyrix plex-refresh` sends; see [Plex](#plex) | tested |
| Jellyfin | 12.4.0 | 2026-12-14 | yes | yes | nothing with real-time monitoring on, a library scan with it off | tested |
| Navidrome | 0.65.0 | 2026-12-14 | yes | yes | nothing with its default watcher, a quick scan with the watcher off | tested |
| Emby | - | - | not tested | not tested | not tested | untested |
| Kodi | - | - | not tested | not tested | not tested | untested |
| Music Assistant | - | - | not tested | not tested | not tested | untested |
| Subsonic clients | - | - | not tested | not tested | not tested | untested |

plyrix writes no embedded lyrics, so a client that prefers lyrics embedded in the audio file may show those instead.

Jellyfin and Navidrome were tried by `tests/gates/test_server_compat.py`, which re-runs the test.

The tested Plex server has Plex Pass. Whether Plex shows local lyrics without it is not known. plyrix's own lookups go only to your LRCLIB. A Plex album refresh is Plex's own action, and plyrix has not measured its network use, for example whether it asks Plex's online metadata agents.

## Plex

A Plex library scan doesn't attach new sidecars, but an album metadata refresh does. `plyrix plex-refresh` asks your local Plex Media Server to refresh each album that gained or changed a sidecar, one album per request, waiting `plex_pace` seconds after each.

```sh
export PLYRIX_PLEX_URL=http://localhost:32400 PLYRIX_PLEX_SECTION=1
export PLYRIX_PLEX_TOKEN=...   # or a secret file, see Settings
uv run plyrix plex-refresh --dry-run
uv run plyrix plex-refresh --limit 50
uv run plyrix plex-refresh
```

Tested on PMS 1.43.4.10903, 2026-11-10 and 2026-11-11:

- Synced lyrics from a local `.lrc` scrolled in Plexamp, with the first line shown.
- A library scan does not attach a new sidecar; an album metadata refresh does, within about 30 s.
- plyrix's hidden temp files are ignored.
- An empty `.lrc` attaches with no timing; replaced in place, it keeps its stream and serves the timed text after a refresh.
- An `.lrc` without timestamps attaches but isn't timed, which is why plain lyrics go to `.txt`.
- With both `.lrc` and `.txt`, Plex lists both, the `.lrc` timed. Deleting a sidecar and refreshing removes its stream.

`plyrix run` never contacts Plex. The refresh is a separate step, which a scheduler runs after each run. While one of them holds the state database, the other waits its turn by stopping with exit code 75. With no `plex_url` set, `plex-refresh` says so and exits 0, so the step can stay in a schedule.

Every sidecar a run writes or adopts is queued for a refresh, and stays queued until Plex accepts the refresh of its own track's album, or of every album in its folder if Plex lists no track of that name there. A run or a refresh that is interrupted loses nothing: what is still queued is refreshed next time. A folder Plex doesn't list yet, perhaps because Plex hasn't scanned it, stays queued and counts as `not_in_plex`. With `plyrix watch` running, such a folder is retried within minutes. A large `not_in_plex` usually means `plex_music_root` doesn't match the path Plex sees for the library. plyrix compares its paths with Plex's as POSIX paths, byte for byte.

Before a first refresh of a large backlog, run it with `--dry-run`, which sends nothing and changes nothing, and prints how many albums it would refresh. Then use `--limit N` to send at most N album refreshes per drain. A sidecar whose albums don't fit in what is left of the limit stays queued for the next drain, and the drain moves on to the next one, so each drain makes progress.

| Count | What it says |
|---|---|
| `queued_sidecars`, `queued_folders` | Sidecars waiting for a refresh, and the folders they are in. |
| `albums_to_refresh` | The albums this drain sends, or a dry run would send, within `--limit`. |
| `refreshed`, `refresh_failed` | Album refreshes Plex accepted, and ones it refused or failed. |
| `cleared_folders`, `cleared_sidecars` | Folders with no sidecar still queued, and sidecars no longer queued, because Plex accepted the albums they need. |
| `not_in_plex` | Queued folders Plex doesn't list. They stay queued. |
| `outside_root` | Queued folders outside the music root, which plyrix can't map to Plex's path. They stay queued. |
| `left_by_limit` | Queued folders with a sidecar left for the next drain by `--limit`, or by the Lidarr hook's time budget. |

`--report FILE` writes these counts to a JSON file, with `command` set to `plex-refresh` and `end_reason` set to `finished` or `plex_unavailable`. Only the flag writes one, so the `report_file` setting stays the run's. Like the run's report, it holds no paths and no titles, and it never holds `plex_url` or the token.

### Plex refresh exit codes

| Code | Meaning |
|---|---|
| 0 | Every album sent was refreshed, or nothing was queued. Folders Plex doesn't list don't change this. |
| 1 | Plex didn't answer, or refused the token, before anything was sent, so nothing was refreshed. |
| 2 | A setting is wrong, or `plex_section` isn't a music library on that server. |
| 3 | Plex refused or failed at least one album refresh. Those folders stay queued, and a refused one names `plex_token`. The drain stops at the first refusal, or after three failures in a row, and leaves the rest queued. |
| 75 | Another plyrix run is using the state database. |

### Checking that lyrics attached

Plex accepting a refresh doesn't prove it attached the sidecar. `plyrix plex-check` asks Plex what it attached for a sample of sidecars, 10 by default, picked at random from those whose album refresh Plex already accepted. `--sample N` checks N instead. A PATH checks one track, one sidecar, or every published sidecar in an album folder, whether or not its refresh is still queued.

```sh
uv run plyrix plex-check
uv run plyrix plex-check --sample 50 --verbose
uv run plyrix plex-check "$PLYRIX_MUSIC_ROOT/Artist/Album"
```

Each sidecar gets one verdict:

| Verdict | What Plex shows | Passes for |
|---|---|---|
| `local_timed` | A lyric stream from the sidecar, which Plex says is timed. | `.lrc` |
| `local_untimed` | A lyric stream from the sidecar, which Plex says isn't timed, or doesn't say. | `.txt` |
| `provider` | Lyrics from an online provider only, not from the sidecar. | neither |
| `none` | No lyrics, or no track for the sidecar. | neither |

A `.lrc` passes only when Plex lists a lyric stream from the sidecar itself and says that stream is timed. Lyrics from an online provider don't count, even timed ones. A `.txt` passes as `local_untimed`.

Plex refreshes an album in the background after it accepts the request, so a check straight after a drain can fail and pass a few minutes later. plyrix never queues a sidecar again after a failed check, and a check changes nothing in the state database. To learn whether a stream is timed, the check reads Plex's lyric stream, which holds the lyrics, and keeps nothing from it but that one flag. No lyrics or titles appear in its output or its report.

| Count | What it says |
|---|---|
| `checked`, `passed`, `failed` | Sidecars checked, and whether each got the verdict its kind should. |
| `local_timed`, `local_untimed`, `provider`, `none` | Sidecars with each verdict. |
| `not_in_plex` | Sidecars counted as `none` because Plex doesn't list their track. |
| `unreadable` | Sidecars counted as `local_untimed` because Plex's stream body didn't say whether it is timed, or the stream was gone. A stream request Plex fails or refuses stops the check with exit code 1 instead. |

`--verbose` also prints each sidecar's path, relative to the music root, and its verdict. `--report FILE` writes the counts as `plex-refresh` does, with `command` set to `plex-check`. Unlike `plex-refresh`, `plex-check` stops with exit code 2 when `plex_url` isn't set, as the check was asked for.

### Plex check exit codes

| Code | Meaning |
|---|---|
| 0 | Every sidecar checked passed, or none has had its album refreshed yet. |
| 1 | Plex didn't answer, or refused the token, so the check is incomplete. |
| 2 | A setting is wrong, `plex_section` isn't a music library, or no sidecar is published at the PATH given. |
| 3 | At least one sidecar didn't get the verdict its kind should. Nothing is queued again. |
| 75 | Another plyrix run is using the state database. |

## Lidarr

plyrix can run on each album Lidarr imports, so new music gets lyrics without waiting for the scheduled run. `plyrix lidarr-hook` is made for Lidarr's Custom Script connection: it runs plyrix on just the folders of the album Lidarr imported, and then refreshes that album in Plex when Plex is configured.

### Why after import

Run plyrix from Lidarr after it imports an album, not from a download client such as qBittorrent when a download completes. Lidarr renames and moves files on import, so a sidecar written in the download folder would be left behind or misnamed. Lidarr runs the connection after the files are in their final library folders, and passes their paths to the script.

### Connecting Lidarr

1. In Lidarr, open Settings, Connect, and add a Custom Script.
2. Tick both On Release Import and On Upgrade. On Upgrade alone does nothing, as Lidarr only reaches it from inside Release Import.
3. Set Path to the shim for your route, below. Lidarr passes the script no arguments.
4. Press Test. A Test event does no work: it checks that the settings load, that `music_root` is a folder and that the spool can be written, and Lidarr shows an error when one of them fails.

Lidarr describes the album in `Lidarr_EventType`, `Lidarr_AddedTrackPaths`, `Lidarr_DeletedPaths`, `Lidarr_Artist_Path` and `Lidarr_Album_Id`, as its source spells them. Lidarr 3.1.0.4875 on Linux sets them in lowercase, such as `lidarr_eventtype`, as a real Lidarr showed on 2026-11-15, so plyrix and the shims read either spelling. An upgrade is an import with `Lidarr_DeletedPaths` set. Every other event, Rename included for now, is ignored and left to the next scheduled run. plyrix runs the folders that hold the added tracks, every disc of a multi-disc album in one run, or the artist folder when those folders can't be found. A folder outside `music_root` is refused. When none of them exists where plyrix sees the library, which is how a wrong `lidarr_path_map` looks, the hook says so on stderr and queues the album. A drain that runs before the map is fixed can't find the album either, and moves its file to `failed/` in the spool, so fix the map, then move the file back as shown under [Never holding up Lidarr](#never-holding-up-lidarr).

Lidarr runs the script inside its import and waits for it, so the hook keeps to a time budget, described below.

### Routes

| Route | Shim | Notes |
|---|---|---|
| Lidarr and plyrix in separate containers (recommended) | `examples/lidarr/lidarr-spool.sh` | `examples/lidarr/compose.lidarr.yaml`, a spool folder both containers mount, `DRAIN_SCHEDULE`, and `PLYRIX_LIDARR_PATH_MAP` for Lidarr's `/music` |
| Lidarr on the host | `examples/lidarr/plyrix-hook.sh`, or `examples/lidarr/plyrix-hook-compose.sh` | The first runs plyrix installed on the host, the second plyrix's compose service |
| plyrix inside Lidarr's container | `examples/lidarr/plyrix-hook.sh` | Needs Python 3.12 or later in the Lidarr image. Not tested end to end |

Don't mount the Docker socket into Lidarr's container to reach plyrix from there: that hands Lidarr root on the host.

**Separate containers.** The linuxserver Lidarr image has a shell, but no Python and no docker CLI. So the shim writes each import as one file in a folder both containers mount, and the `plyrix-cron` service runs `plyrix drain` every few minutes.

```sh
mkdir -p /srv/plyrix-spool
export LIDARR_SPOOL=/srv/plyrix-spool LIDARR_MUSIC=/music
docker compose -f compose.yaml -f examples/lidarr/compose.lidarr.yaml up -d
```

Mount the same folder into Lidarr's container at `/plyrix-spool`, copy `lidarr-spool.sh` into Lidarr's config folder, and set the connection's Path to it, for example `/config/lidarr-spool.sh`. Lidarr's user, its `PUID`, writes the folder, and plyrix's `CONTAINER_USER` reads and removes files in it, so run both as one uid. Don't share plyrix's `STATE_DIR` with Lidarr. The override maps `LIDARR_MUSIC` onto `MUSIC_ROOT` in `PLYRIX_LIDARR_PATH_MAP`, and `DRAIN_SCHEDULE` defaults to every 5 minutes, so an import waits at most that long.

**Lidarr on the host.** With plyrix installed on the host, for example with `uv tool install plyrix`, set Path to `plyrix-hook.sh`, which runs `plyrix lidarr-hook` with the settings in Lidarr's environment or plyrix's config file. To use plyrix's compose service instead, set Path to `plyrix-hook-compose.sh`, and set `COMPOSE_FILE` to plyrix's `compose.yaml` in Lidarr's environment. It runs `docker compose run --pull never --rm --no-deps -T`, passing the five Lidarr names through:

- `--pull never` keeps an import from pulling or building plyrix's image.
- `--no-deps` doesn't wait for LRCLIB's long health check start period.
- `-T`, as Lidarr gives the script no terminal.

If plyrix can't run at all, because it isn't on Lidarr's `PATH`, Docker is stopped, `COMPOSE_FILE` is unset or the image isn't built, either shim queues the import in `PLYRIX_LIDARR_SPOOL`, as `lidarr-spool.sh` does, and still exits 0. So set `PLYRIX_LIDARR_SPOOL` in Lidarr's environment to plyrix's spool folder, as the host sees it, which is `lidarr-spool` in `STATE_DIR` for the compose service, and let Lidarr's user write it. The compose shim doesn't pass it into the container. Without it, the shim says so on stderr, and the album waits for the next scheduled run. A Test still exits 1, so Lidarr shows the broken setup.

Where Lidarr sees the library at another path than plyrix does, map it, for example `PLYRIX_LIDARR_PATH_MAP='["/music=/srv/music"]'`. Schedule `plyrix drain` as well, so an album the hook queued doesn't wait for the daily run. With plyrix on the host, add it to cron:

```sh
*/5 * * * * plyrix drain
```

With plyrix's compose service, there is no `plyrix` on the host, so set `DRAIN_SCHEDULE` where `docker compose up -d` runs, for example `DRAIN_SCHEDULE='*/5 * * * *'`, and the cron-mode container then drains the queue the hook fills in `STATE_DIR`.

**plyrix inside Lidarr's container.** The linuxserver Lidarr image has no Python, so this needs Python 3.12 or later added to it. LRCLIB has to be reachable from Lidarr's network too: the shipped compose file publishes LRCLIB on the host's loopback only, so put Lidarr on plyrix's compose network and set `PLYRIX_LRCLIB_URL=http://lrclib:3300/api`. This route was not tested end to end.

### Never holding up Lidarr

The hook exits 0 for every event but a Test with a broken setup, and reports problems in Lidarr's log, which records a script's stderr as errors and its stdout at debug level. It works on the album, then on albums queued earlier, for up to `lidarr_budget` seconds, 60 by default. It checks the budget between tracks, between queued albums, and before each Plex listing and refresh, but never stops a step part way, so the step under way when the budget runs out adds its own time: one track's LRCLIB lookups, LRCLIB's readiness check, or a Plex listing of the whole music section, page by page. Each request waits at most 30 seconds, so a server that stops answering can hold the import about that long past the budget, and a slow Plex listing of a large section longer.

When another plyrix run holds the state database, the state database can't be used, LRCLIB is unavailable, the budget runs out, or the hook stops on an unexpected error before the album has run, the album is queued as one file in `lidarr_spool`, and Lidarr waits on nothing more. A queued file holds Lidarr's own paths, so a later drain applies the path map as it is then. Queued albums are run by:

- the next hook, after its own album, within what is left of its budget;
- `plyrix drain`, which removes a file only once its album's run has finished;
- a whole-library `plyrix run` that finishes, which removes the files queued before it started, as it covered them.

`plyrix watch` uses the same queue, as [Watching for new music](#watching-for-new-music) describes.

A file that can't be run, because it is corrupt or unreadable, isn't an import, or names nothing inside `music_root`, is moved to `failed/` in the spool, so it can't block the queue. Fix the cause, such as `lidarr_path_map`, then move the files back into the spool as plyrix's user, and the next drain runs them:

```sh
mv /srv/plyrix-state/lidarr-spool/failed/*.event /srv/plyrix-state/lidarr-spool/
```

The folder is `lidarr_spool`, which is `lidarr-spool` beside the state database by default, so `lidarr-spool` in `STATE_DIR` for the compose service. A file the drain still can't run goes back to `failed/`. A drain that finds `music_root` missing or empty, as it is while the library is unmounted, runs nothing and moves nothing, so the queue waits for the remount.

| Count | What it says |
|---|---|
| `queued` | Albums in the spool when the drain started. |
| `drained` | Albums run and removed from the spool. |
| `waiting` | Albums with a track changed in the last `watch_settle` seconds. Their file stays queued for a later drain, and the exit code is unchanged. |
| `left` | Albums still queued for the next drain, including those waiting. |
| `quarantined` | Files moved to `failed/`. |
| `failed_tracks` | Tracks in drained albums whose write, file read or LRCLIB lookup failed. The next run tries them again. |
| `written` | Lyric files the drain wrote, `.lrc` and `.txt` together. |

The hook runs its own album whatever its files' times, as Lidarr fires it after its import has finished. A drain keeps the `watch_settle` window, so an album queued while its files were still arriving is kept and run by a later drain, and the albums after it still run. A whole-library `plyrix run` that left any file settling keeps the queue, because it has not covered those albums.

### Lidarr hook exit codes

| Code | Meaning |
|---|---|
| 0 | A Test whose setup works, and every other event whatever happened: an album that was run, queued or refused, a wrong setting, or a tripwire stop. Problems go to stderr, which Lidarr logs as errors. |
| 1 | A Test event found that the settings don't load, `music_root` isn't a folder, or `lidarr_spool` can't be written. |
| 2 | `Lidarr_EventType` isn't set, so Lidarr didn't run it. |

### Drain exit codes

| Code | Meaning |
|---|---|
| 0 | Every queued album was run, nothing was queued, or another plyrix run holds the state database, so the albums wait for the next drain. |
| 1 | LRCLIB is unavailable. The albums stay queued. |
| 2 | A setting or the state database is wrong, a spool file can't be removed or moved, `failed/` in the spool is a symlink, the spool can't be listed, or `music_root` is missing or empty, as an unmounted library is. The albums stay queued. |
| 3 | A file was moved to `failed/`, or tracks in a drained album failed. |
| 4 | The drain stopped on an unexpected error. The album it was running and those after it stay queued, so the same error can stop the next drain too; the stderr line names the error. |
| 70 | The write tripwire stopped the drain. |

### Plex and the hook

With Plex configured, the hook and `plyrix drain` refresh only the albums in the folders they just ran, paced by `plex_pace` and within the budget, and print the refresh counts. The hook refreshes its own album at once. A drain refreshes Plex once, after its last album, for every album it ran, so Plex is listed once per drain however many albums were queued. An album Plex hasn't scanned yet counts as `not_in_plex` and stays queued for the next `plyrix plex-refresh`, as does one the budget left. Without Plex settings, the new sidecars wait in the refresh queue as every sidecar does.

### What Lidarr does with plyrix's sidecars

Tested on Lidarr 3.1.0.4875, the linuxserver image, in a scratch instance on 2026-11-10, with sidecars written after Lidarr imported the album, which is how plyrix writes them:

- Lidarr tracked none of plyrix's `.lrc` or `.txt` files, under the library's naming or Lidarr's default naming.
- A Lidarr rename left every sidecar behind at its old name, in the old folder. plyrix's next run or drain writes fresh ones beside the renamed tracks, and removes the old-name ones it wrote that are unchanged. An edited file, or one plyrix didn't write, stays. When a rename moves the tracks to another folder, the old folder is left with no audio file, and plyrix removes nothing there.
- The arr-scripts `LyricExtractor` script (v1.5, commit `c959f71`), part of Lidarr Extended, deletes every `.lrc` in the album folder when it runs, and keeps `.txt` files. Disable it, or accept that plyrix writes the `.lrc` again on the next hook, drain or run.
- Sidecars arriving inside a download were not tested.

Tested end to end on Lidarr 3.1.0.4875 on 2026-11-15, in a throwaway Lidarr with a copied album: Lidarr's Test passed with a writable spool and failed with an unwritable one, a real import fired `lidarr-spool.sh` once, `plyrix drain` then wrote the album's sidecars and left its audio byte-identical, and with the state database held the hook queued the album and a later drain ran it. That import went through Lidarr's manual import, as its automatic folder scan didn't identify the copy within a minute.

Not tested, from Lidarr's source: Lidarr's own Import Extra Files setting handles only lyric files that arrive with a download, so it doesn't pick up plyrix's later sidecars. A `.lrc` that does arrive with a download is one plyrix didn't write, so plyrix leaves it in place, as for any sidecar that isn't its own. An upgrade whose new file has a different name leaves the old name's sidecar behind, and plyrix's next run or drain removes it if plyrix wrote it and it is unchanged.

## Explain, reject and remove

Three commands for looking at one track, undoing a wrong match, and taking plyrix's lyric files out of a folder. None of them touches an audio file, and none removes a lyric file plyrix did not write.

### Explain

`plyrix explain PATH` shows why one track did or did not get lyrics. PATH is a track in the music root, or its `.lrc` or `.txt`. It changes nothing: it writes no file and nothing in the state database. It asks your LRCLIB exactly what a run asks, through the same lookup plan, so what it shows is what the next run would find.

```sh
uv run plyrix explain "/srv/music/Example Artist/Example Album/01 Example Song.flac"
```

It prints one line per fact, in this order, each starting with a word:

- `tag`: the artist, album artist, title, album and duration read from the file.
- `search`: the artist and title plyrix asks LRCLIB for, after the clean-up a run applies.
- `step`: one line per request sent to LRCLIB, numbered, with LRCLIB's answer and how many rows came back.
- `candidate`: one line per row LRCLIB returned, with its id, artist, title, album and duration, how many lines its synced and plain lyrics hold, whether it is instrumental, and `accepted` or the reason it was passed over. It never prints lyric text.
- `rejected`: the LRCLIB ids you rejected for this track, or `none`.
- `verdict`: what a run would take, which is `synced`, `plain`, `instrumental` or `no_match` with its reason. A match ends `fallback yes` when the row's title differs from the track's only in its qualifiers, such as a remaster, and `fallback no` otherwise.
- `ledger`: the row the state database holds for the track, or `ledger none`.
- `sidecar`: for each of the `.lrc` and `.txt` names, whether the file is absent, plyrix's, edited since plyrix wrote it, not plyrix's, or not a file, and with the origin the state database holds.

A track a run would skip (excluded, a symlink, not a regular file, still settling, or sharing its name with another audio file) is explained with a `skipped` line and no lookup, and an untagged one with `not looked up: untagged`. The tags are printed on explain's own output only, with anything outside printable ASCII escaped, and are written nowhere else, so keep that in mind before pasting its output into an issue.

explain does not wait for a run or drain that holds the state database. It reads the ledger as last committed, so a track a run is working on shows what the last commit holds. It exits 75 only when LRCLIB is not ready or the state database changed on two reads in a row while explain read it; it still prints the tags, ledger and sidecar lines first when it can.

### Explain exit codes

| Code | Meaning |
|---|---|
| 0 | The account was printed, whatever it says: a match, no match, an untagged or skipped track. |
| 1 | PATH names no track a run would look at. |
| 2 | PATH is outside `music_root`, or a setting or the state database is wrong. |
| 70 | The write tripwire stopped the command. |
| 75 | LRCLIB is not ready, or the state database changed on two reads in a row while explain read it. |

### Reject

`plyrix reject PATH` undoes a wrong match. PATH is a track in the music root, or its `.lrc` or `.txt`. It records the LRCLIB ids the track's lyric files came from as rejected, removes the `.lrc` and `.txt` plyrix wrote from them, and forgets the track's row. The next run or drain looks the track up again, and never takes a row you rejected for it. If LRCLIB holds another row for the track, that one is used; if not, the track counts under `no_match_user_rejected`.

```sh
uv run plyrix reject --dry-run "/srv/music/Example Artist/Example Album/01 Example Song.flac"
uv run plyrix reject "/srv/music/Example Artist/Example Album/01 Example Song.flac"
```

It asks for no confirmation, so run it with `--dry-run` first, which hashes and prints what it would do and changes nothing. It prints a `rejected` line per LRCLIB id, then one line per file, relative to the music root:

- `removed`: a file plyrix wrote that still hashes as plyrix wrote it, now gone.
- `left_edited`: a file that changed since plyrix wrote it. It stays, and plyrix no longer tracks it.
- `left_not_written`: a file plyrix did not write, or only adopted, such as one you put there. It stays.
- `missing`: a file plyrix wrote that is not there, in a folder that holds no audio file or can't be listed, as an unmounted one looks. plyrix keeps its record until the folder is back.
- `failed`: a file that could not be removed, or that still held plyrix's bytes but had its permissions, owner or times changed while it was checked. The rejection is already recorded, and running the command again tries it again.

If you edited a lyric file plyrix wrote and plyrix now treats it as yours, `reject` still blocks the LRCLIB row it came from and leaves your file in place.

A dry run ends `dry run: nothing changed`. It reads a copy of the state database and takes no lasting lock, so it never waits for a run. A run that starts while that copy is made can still find the state database busy and stop with exit code 75. Without `--dry-run`, with the state database in use by another plyrix run, reject stops with exit code 75. Plex hears of the removed files at the next `plyrix plex-refresh`.

A rejection is keyed by the audio file's path, so renaming the track loses it: the renamed file is a new track to plyrix, and a run may take the rejected row again. Reject it again under its new name.

### Reject exit codes

| Code | Meaning |
|---|---|
| 0 | The rejection was recorded and every file it named was removed or left as listed. |
| 1 | PATH names no track, or the track has no LRCLIB match to reject. |
| 2 | PATH is outside `music_root`, or a setting or the state database is wrong. |
| 3 | A file could not be removed. The rejection is recorded and the track is kept in the state database, so running reject again picks it up. |
| 70 | The write tripwire stopped the command. |
| 75 | Another plyrix run is using the state database, or `music_root` is missing or empty, as an unmounted library is. Nothing changed. |

### Remove

`plyrix remove PATH` takes plyrix's lyric files out from under PATH: a folder, a track, or one `.lrc` or `.txt`, inside the music root. It removes a file only when plyrix wrote it and it still hashes as plyrix wrote it. It prints one `name=value` line for each of `removed`, `left_edited` and `left_not_written`, and for `missing` and `failed` when there are any, then a line for each file left, relative to the music root. `removed` counts files taken out, `left_edited` files changed since plyrix wrote them, which stay and which plyrix no longer tracks, `left_not_written` files plyrix did not write, or only adopted, `missing` files plyrix wrote that are not there, in a folder that holds no audio file or can't be listed, whose record plyrix keeps until the folder is back, and `failed` files that could not be removed, or whose permissions, owner or times changed while they were checked. A file already gone from a folder that still holds audio is forgotten, and counted nowhere.

```sh
uv run plyrix remove --dry-run "/srv/music/Example Artist/Example Album"
uv run plyrix remove "/srv/music/Example Artist/Example Album"
```

`--dry-run` hashes only and ends `dry run: nothing changed`. It reads a copy of the state database and takes no lasting lock, so it never waits for a run. A run that starts while that copy is made can still find the state database busy and stop with exit code 75. Without `--dry-run`, the albums remove took files from are queued for the next `plyrix plex-refresh`, so Plex hears of them.

remove keeps what each track's last lookup found, so it does not stop the next run writing the files again. To keep plyrix away from a folder, put it in `excludes` (see [Settings](#settings)) as well. If the state database has never been made, there is nothing to remove, and remove prints zero counts and makes none.

### Remove exit codes

| Code | Meaning |
|---|---|
| 0 | Every file plyrix wrote under PATH was removed, or nothing was there to remove. Files left as listed do not change this. |
| 1 | PATH does not exist. |
| 2 | PATH is outside `music_root`, or a setting or the state database is wrong. |
| 3 | A file could not be removed. The next try picks it up. |
| 70 | The write tripwire stopped the command. |
| 75 | Another plyrix run is using the state database, or `music_root` is missing or empty, as an unmounted library is. Nothing changed. |

## Troubleshooting

Find the symptom, run the command it names, and follow the link for the detail. `plyrix explain`, `plyrix doctor`, `plyrix health` and `plyrix plex-check` only look. `plyrix reject` and `plyrix remove` delete lyric files plyrix wrote, and both take `--dry-run`.

### No lyrics for a song

Run `plyrix explain` on the track, with the track's path. Its `skipped`, `verdict` and `candidate` lines say which of these it is:

- `not looked up: untagged`: the file has no artist or title tag. plyrix reads tags and never writes them, so tag the file in your tagger and run again.
- `skipped excluded`, `skipped symlink`, `skipped settling` or `skipped stem_collision`: a run passes the track over. `settling` means it changed within `watch_settle` seconds, so run again later. A stem collision is two audio files with one name before the suffix, so rename one.
- `skipped unreadable`: the name is a FIFO, a device or another file that is not a regular file, named like audio. A run counts it as `unreadable`.
- `verdict no_match` with `not_found`: your LRCLIB holds no row for the song, or the dump is older than the song. [Keeping LRCLIB current](#keeping-lrclib-current) says how to load a newer dump.
- `verdict no_match` with a `doubtful` reason: LRCLIB answered, but the `candidate` lines show a field that did not agree with the tags: the artist, the title, the duration or a version word such as live or acoustic. Fix the tag, or leave it if the row is a different recording.
- LRCLIB stopped answering or is still building its search index: `plyrix explain` stops with exit code 75, and `plyrix doctor` says which. [Doctor](#doctor) lists what it checks.

The counts a run prints name each reason as a total; [Reading the counts](#reading-the-counts) lists them.

### Wrong lyrics or the wrong version

Run `plyrix explain` on the track. The `verdict` line gives the LRCLIB id plyrix took, the `candidate` lines show the other rows LRCLIB returned, and `fallback yes` means the row's title differs from the track's only in its qualifiers, such as a remaster. If the row is wrong, run `plyrix reject --dry-run` on the track to see what it would remove, then `plyrix reject`. The next run looks the track up again and never takes that row. [Reject](#reject) says what it leaves alone, and that renaming the track loses the rejection.

### Lyrics do not show in Plex

A Plex library scan does not attach a new lyric file, but an album metadata refresh does. Run `plyrix plex-check` on the album folder to see what Plex attached, then `plyrix plex-refresh` to send the refreshes that are queued. A large `not_in_plex` count usually means `plex_music_root` does not match the path Plex sees, and `plyrix doctor` checks that a folder of the Plex library matches it. [Plex](#plex) has the detail, and [Checking that lyrics attached](#checking-that-lyrics-attached) the verdicts. Whether Plex shows local lyrics without Plex Pass is not known; see [Servers](#servers).

### Lyrics do not show in Jellyfin or Navidrome

First run `plyrix explain` on the track: its `sidecar` lines say whether the lyric file is there and plyrix's. If it is, the server has not noticed it. Jellyfin notices a later file by itself with real-time monitoring on, and needs a library scan with it off. Navidrome notices it by itself with its default watcher, and needs a quick scan with the watcher off. [Servers](#servers) has the versions tried.

### The watcher sees nothing

Run `plyrix health`: it says whether the watcher is alive and in which mode, and whether its last audit missed folders. Run `plyrix doctor` to see the mount type of `music_root` and the watch limit. On NFS, SMB and FUSE filesystems file events may not arrive, so the watcher scans folder times on a timer instead, and a change made from another machine shows up after the next scan. Set `watch_mode` to `poll` if the health line suggests it. The daily run is the safety net either way. [Limits](#limits) lists what the watcher cannot see, and [Health check](#health-check) what its line means.

### Old lyric files left after a rename

After a rename, the next run or drain removes the old-name lyric files plyrix wrote, when they are unchanged, and writes new ones beside the renamed tracks. Run `plyrix explain` on the renamed track to see its files. A file you edited, a file plyrix did not write, and any lyric file in a folder left with no audio file are left where they are. Take those out with `plyrix remove --dry-run` and then `plyrix remove` on the old folder; it removes only what plyrix wrote and still hashes as plyrix wrote it. [Remove](#remove) has the detail, and [Lidarr](#lidarr) what a Lidarr rename does.

## Known limitations

What plyrix does not do, or has not been tried on. Each item links to its detail.

- Disk space: plyrix needs a large amount of disk to load LRCLIB's dump, and the figures are kept in one place. See [Disk space](#disk-space).
- Platforms: Linux only, and ZFS is the only filesystem it was measured on. See [Disk space](#disk-space).
- Servers: only Plex, Jellyfin and Navidrome have been tried, at the versions the table gives. Servers not yet tested are not claimed either way. See [Servers](#servers).
- Network mounts and the watcher: on NFS, SMB and FUSE mounts file events may not arrive, so the watcher scans on a timer and a change shows up late. See [Limits](#limits).
- Embedded lyrics: plyrix writes sidecar files and never writes embedded lyrics, so a client that prefers embedded lyrics may show those instead. See [Servers](#servers).
- Rename cleanup skips a folder left with no audio: when a rename moves tracks to another folder, plyrix removes nothing from the old one. See [Lidarr](#lidarr), and [Remove](#remove) to clear it by hand.
- A rejection is keyed by the audio file's path, so a renamed track loses its rejection. See [Reject](#reject).
- remove does not stop later runs: the next run writes the files again unless the folder is in `excludes`. See [Remove](#remove).
- Lidarr: what was measured is one Lidarr version on one date, a rename leaves sidecars behind, one Lidarr Extended script deletes every `.lrc` in an album folder, sidecars arriving inside a download were not tested, and plyrix inside Lidarr's own container was not tested end to end. See [Lidarr](#lidarr).
- Whether the dump's synced lyrics carry `[offset:]` tags, and how players treat them, is not known. It was not checked.
- Whether the lyrics may be used is not known: LRCLIB publishes no licence for the lyric text. See [Lyrics and legal](#lyrics-and-legal).

## Related projects

- [LRCLIB](https://github.com/tranxuanthang/lrclib) is the lyrics server and database plyrix reads, and the source of the dump.
- [lrcget](https://github.com/tranxuanthang/lrcget) is a desktop app that fetches synced lyrics from LRCLIB, for anyone who would rather use a GUI.

## Credits

The lyrics come from LRCLIB and its contributors. [LRCLIB](https://github.com/tranxuanthang/lrclib) is MIT licensed; plyrix builds it from source at a pinned commit and doesn't link it. plyrix never bundles or mirrors the dump.

## Lyrics and legal

plyrix ships no lyrics: not in this repo, its packages, its images or its site. The one exception is the picture on the site's front page, which shows a few lines of "Echoplex" by Nine Inch Nails, used with credit under the song's CC BY-NC-SA 3.0 US licence. It writes sidecars on the user's own machine, from the user's own copy of LRCLIB. plyrix doesn't redistribute LRCLIB's database dump; it links to the official source, https://lrclib.net/db-dumps, and credits LRCLIB.

What is known, checked 2026-12-22:

- LRCLIB's server code is MIT licensed, by its repository.
- LRCLIB publishes Terms of Use (https://lrclib.net/terms) for its website and separate terms for its API. Both say lyrics may be protected by copyright and that you are responsible for your own use of them. LRCLIB does not claim to own third-party lyrics.
- plyrix ships no lyrics and no dump, and grants no rights in either.

What is not known, checked 2026-12-22:

- Neither document mentions the database dump, and no licence for the dump or for the lyric text in it was found there, on https://lrclib.net/db-dumps, at https://lrclib.net/llms.txt or in LRCLIB's repository.
- Lyric text is generally owned by its rightsholders, who may not have licensed what contributors uploaded.

What you do with your local copy is your responsibility. This is not legal advice. This statement was checked again on 2026-12-22, before the first release.

Questions and concerns go in a GitHub issue. Report a security problem privately through https://github.com/patrickclery/plyrix/security/advisories/new.

## License

plyrix is MIT licensed; see [LICENSE](LICENSE).

plyrix isn't tied to one music server. It writes plain lyric files beside your tracks, which Plex, Navidrome and Jellyfin all read.
