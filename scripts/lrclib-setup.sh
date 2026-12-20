#!/usr/bin/env bash
# Load an official LRCLIB dump into LRCLIB's data directory and wait until LRCLIB answers searches.
# Usage: LRCLIB_DATA=DIR lrclib-setup.sh [lrclib-db-dump-[classic-]YYYYMMDDTHHMMSSZ.sqlite3.gz]
#
# With no name, the script asks `$PLYRIX lrclib-newest` which dump is the newest one this LRCLIB
# can load, so there is no listing to open and no name to copy. LRCLIB publishes two editions of
# each dump, Classic (`classic-` before the timestamp in its name) and Full; LRCLIB_DUMP_VARIANT
# picks which one lrclib-newest is asked for, and it is Classic when unset or empty. A name given
# may be of either edition, unless LRCLIB_DUMP_VARIANT is set to the other one.
#
# Steps, in order. Anything that fails stops the script before the old database is touched:
#   1. Check the dump name when one is given, that LRCLIB_DATA is a folder this user can write,
#      and, unless LRCLIB_STOP and LRCLIB_START are both set, that docker compose can read
#      compose.yaml. With no name, after the recovery below, ask `$PLYRIX lrclib-newest` for the
#      newest dump of the edition LRCLIB_DUMP_VARIANT names (classic when unset) and its sizes,
#      and check its answer again here, name and edition, before using any of it.
#   2. Run `$PLYRIX doctor --lrclib-data DIR --dump NAME`, which checks the folder and its free
#      space, counting only NAME's download in DIR/dl, and stop with its exit code if it fails.
#      A dump found by lrclib-newest also hands doctor its exact --size and --unpacked, so the
#      check fits that dump, not a fixed estimate.
#   3. Download DIR/dl/NAME.part from the official host with curl. A transfer that breaks part way
#      (a dropped connection, an HTTP/2 stream error, a timeout, a 5xx) is retried with backoff,
#      resuming from the bytes already on disk, until LRCLIB_DOWNLOAD_RETRIES attempts in a row add
#      nothing (or after 1000 attempts in all). A partial download is never deleted: if it can't be finished, it is kept, so the
#      next run resumes it. Only a fresh range request from the same offset answered with the whole
#      file shows the server can't resume; the script then stops and says how to start again. The finished
#      size must equal the server's HEAD size. A finished DIR/dl/NAME is reused.
#   4. Check the download with `gzip -t`, then rename it to DIR/dl/NAME. The dump has no published
#      checksum, so the gzip CRC is the only integrity check there is.
#   5. Decompress to DIR/db.sqlite3.staged while a running LRCLIB keeps serving the old database,
#      and check the SQLite header. In a container, where no LRCLIB answers before the record,
#      also run `$PLYRIX lrclib-verify DIR/db.sqlite3.staged --name NAME`, as lrclib-update.sh
#      does, and stop with nothing changed when it refuses the file or fails.
#   6. The swap lrclib-update.sh uses, journaled in DIR/.plyrix-update.journal: stop LRCLIB, rename
#      the old database, its WAL and SHM and its search index to db.sqlite3.previous*, rename the
#      staged file to db.sqlite3, and start LRCLIB. With the default start, LRCLIB's image is built
#      from GitHub after step 2, so the start after the swap needs no network.
#   7. Poll LRCLIB's search until its index is ready. If the start or the wait fails on a reload,
#      the old database set is put back and LRCLIB started on it; a first install has nothing to
#      put back, so its new database stays in place. Then record the dump live in plyrix when
#      plyrix is configured (in a container, only when this uid owns the state folder,
#      XDG_STATE_HOME), or print the dump_id to configure, delete the previous set, and say
#      how to delete the download, which is kept.
# The run takes the lock lrclib-update.sh takes (exit 75 when it is held; in a container, exit 0
# when a database is in place, as the update owns it, unless the update's journal says it has
# LRCLIB stopped to move its files, when compose must not start LRCLIB), and first finishes or
# undoes a swap that a crash left part way. When that recovery finds this same dump already in
# place, from a first load cut short or a swap left unrecorded, it isn't loaded again: setup goes
# straight to step 7, or is done.
#
# The plyrix service the PLYRIX example names is compose.yaml's tools-profile one: compose starts it
# only when it is named, as `run` does.
#
# In a container (LRCLIB_CONTAINER=1) the script is a one-shot that compose runs before LRCLIB
# starts. No docker command runs and LRCLIB is never asked anything. LRCLIB isn't running during a
# first load, but it can be on a later `up -d` or after a reboot, and the container can't stop it,
# so a swap over an old database that a crash left part way is never undone here: the script says
# to run lrclib-update.sh on the host, which undoes it, and exits 0 when a database is in place,
# or 1 when none is, or when a rollback stopped part way through putting the old set back. After
# the recovery, a LRCLIB_DATA that already holds a database prints one line and exits 0 at once,
# with no listing request and no change. Otherwise the load is as above, ending when the database
# is in place; LRCLIB builds its search index when it starts, which can take hours.
#
# Environment:
#   LRCLIB_CONTAINER      1 to run as that one-shot, 0 for a host (default: 0)
#   LRCLIB_QUICK_CHECK    in a container, 1 has lrclib-verify run SQLite's quick_check, which
#                         reads every page, 0 skips it (default: 1)
#   LRCLIB_DATA           LRCLIB's data directory (required); compose mounts it at /data
#   LRCLIB_DUMP_VARIANT   which of LRCLIB's two dump editions lrclib-newest is asked for: classic
#                         or full (unset or empty means classic for a setup). Anything else, or
#                         a dump name of the other edition, exits 2 with nothing changed.
#   PLYRIX                the plyrix command (default: plyrix), split into words. In a container:
#                         PLYRIX="docker compose -f CHECKOUT/compose.yaml run --rm --no-deps plyrix"
#                         with CHECKOUT the checkout's absolute path. --no-deps stops compose
#                         waiting for an LRCLIB that can't be healthy before its first load. The
#                         plyrix service mounts LRCLIB_DATA at the same path, read-only, so doctor
#                         measures the same folder.
#   LRCLIB_DUMP_BASE      where dumps are fetched; unset or empty means LRCLIB's own host,
#                         https://db-dumps.lrclib.net (with no name given it must be http or
#                         https, as lrclib-newest reads it too, or the script exits 2; with a
#                         name, tests may point it at file://)
#   LRCLIB_DUMP_LISTING   the dump listing lrclib-newest reads when no name is given, http or
#                         https (default: the listing lrclib-update.sh reads; empty means the
#                         default)
#   LRCLIB_STOP           command that stops LRCLIB (default: docker compose stop lrclib)
#   LRCLIB_START          command that starts LRCLIB (default: docker compose up -d --no-build
#                         --no-deps lrclib, after `docker compose build lrclib` before the
#                         download; --no-deps keeps compose from starting the one-shot lrclib-setup)
#   LRCLIB_COMPOSE_DIR    a one-file install's folder, holding its compose.yaml and .env: compose
#                         then runs with --project-directory there, so LRCLIB is stopped and
#                         started with that install's pin, LRCLIB_DATA, LRCLIB_USER and
#                         LRCLIB_PORT, not the checkout's (default: unset, the checkout's
#                         compose.yaml). Before anything else, the script reads those three from
#                         that .env as compose does: LRCLIB_DATA must name the same folder, and a
#                         LRCLIB_USER or LRCLIB_PORT given to the script must match, or it exits 2.
#   MUSIC_ROOT, STATE_DIR passed to compose if set; else a placeholder, as only the plyrix-image
#                         services use them. With LRCLIB_COMPOSE_DIR, the folder's .env sets them
#   LRCLIB_URL            LRCLIB's API (default: http://127.0.0.1:${LRCLIB_PORT:-3300}/api; with
#                         LRCLIB_COMPOSE_DIR the LRCLIB_PORT of that folder's .env, and when
#                         compose starts LRCLIB from the checkout, the checkout's .env's)
#   LRCLIB_DOWNLOAD_RETRIES  download attempts in a row that add no bytes before giving up
#                         (default: 10); one that adds bytes starts the count again
#   LRCLIB_RETRY_SECONDS  first wait between download attempts, doubled after each attempt that
#                         adds nothing, up to 300 (default: 5)
#   LRCLIB_READY_TIMEOUT  seconds to wait for the search index (default: 43200, as it can take hours)
#   LRCLIB_GET_TIMEOUT    seconds lrclib-update.sh waits for /api/get after a swap (default: 600)
#   LRCLIB_POLL_SECONDS   seconds between polls (default: 30)
#
# Exit codes: 0 ready, 1 a download, check or wait failed, 2 a bad argument, folder or dump URL,
# or doctor's, 75 an update or another setup holds the lock (in a container, only while no
# database is in place, or while the update has LRCLIB stopped).
set -euo pipefail

usage() {
  echo "usage: LRCLIB_DATA=DIR lrclib-setup.sh [lrclib-db-dump-[classic-]YYYYMMDDTHHMMSSZ.sqlite3.gz]" >&2
  exit 2
}

# The download, unpack, compose and wait steps are shared with lrclib-update.sh (D-03).
. "$(dirname "${BASH_SOURCE[0]}")/lib/lrclib-dump.sh"

[ "$#" -le 1 ] || usage
name=${1:-}
if [ "$#" -eq 1 ]; then
  [[ $name =~ $dump_name_re ]] || usage
fi

# 1. the dump name, LRCLIB_DATA, the settings and compose, then the lock lrclib-update.sh takes
# too, and the recovery of a swap a crash left part way
dump_init lrclib-setup
quick_check=${LRCLIB_QUICK_CHECK:-1}
[[ $quick_check =~ ^[01]$ ]] || dump_fail "LRCLIB_QUICK_CHECK must be 0 or 1" 2
# A name of one edition under a setting for the other is a contradiction, not a request.
if [ -n "$name" ] && [ -n "$dump_variant" ]; then
  case $name in
    lrclib-db-dump-classic-*) name_variant=classic ;;
    *) name_variant=full ;;
  esac
  [ "$name_variant" = "$dump_variant" ] ||
    dump_fail "the dump named isn't the edition LRCLIB_DUMP_VARIANT names, so nothing was changed" 2
fi
dump_lock
dump_what="the load of"
dump_retry_hint="running lrclib-setup.sh again tries it again"
dump_recover
db=$LRCLIB_DATA/db.sqlite3

# In a container a database already in place means the load is done, and every later start of the
# one-shot returns here. A load that recovery just finished is not skipped, as it still has its
# record to make.
if [ "$container" -eq 1 ] && [ -z "${dump_recovered_live:-}${dump_recovered_first:-}" ] &&
  [ -e "$db" ]; then
  echo "lrclib-setup: LRCLIB_DATA already holds a database, so nothing is loaded; for newer dumps, see Keeping LRCLIB current in plyrix's README"
  exit 0
fi

# With no name, a load that recovery found in place is the one to go on with, which needs no
# network. Otherwise lrclib-newest names the dump and its sizes.
size_args=()
if [ -z "$name" ]; then
  name=${dump_recovered_live:-${dump_recovered_first:-}}
fi
if [ -z "$name" ]; then
  listing=${LRCLIB_DUMP_LISTING:-https://lrclib-db-dumps.bu3nnyut4y9jfkdg.workers.dev} # gitleaks:allow
  base=${LRCLIB_DUMP_BASE:-https://db-dumps.lrclib.net}
  rc=0
  want=${dump_variant:-classic}
  verdict=$("${plyrix_cmd[@]}" lrclib-newest --listing "$listing" --base "$base" \
    --variant "$want") || rc=$?
  if [ "$rc" -eq 2 ]; then
    dump_fail "LRCLIB_DUMP_LISTING or LRCLIB_DUMP_BASE isn't an http or https URL with a host, so nothing was changed" 2
  fi
  [ "$rc" -eq 0 ] ||
    dump_fail "plyrix lrclib-newest found no dump this LRCLIB can load, so nothing was changed"
  read -r word name size unpacked version extra <<<"$verdict" || true
  # The name becomes a URL and a path, so it is checked here again, whatever printed it.
  if [ "${word:-}" != newest ] || [ -n "${extra:-}" ] ||
    ! [[ ${name:-} =~ $dump_name_re ]] ||
    { [ "$want" = classic ] && [[ ${name:-} != lrclib-db-dump-classic-* ]]; } ||
    { [ "$want" = full ] && [[ ${name:-} == lrclib-db-dump-classic-* ]]; } ||
    ! [[ ${size:-} =~ ^[0-9]{1,13}$ ]] || ! [[ ${unpacked:-} =~ ^[0-9]{1,15}$ ]] ||
    ! [[ ${version:-} =~ ^[0-9]{1,3}$ ]]; then
    dump_fail "plyrix lrclib-newest printed a line this script can't use, so nothing was changed"
  fi
  # A load can run for hours, so say at once which dump it is.
  echo "lrclib-setup: loading $name, $size bytes to download"
  size_args=(--size "$size" --unpacked "$unpacked")
fi
gz=$LRCLIB_DATA/dl/$name

if [ "${dump_recovered_live:-}" = "$name" ]; then
  # Recovery found this dump swapped in and recorded it live, so nothing is left to do.
  if [ "$container" -eq 1 ]; then
    echo "lrclib-setup: $name is loaded; LRCLIB builds its search index when it starts, which can take hours"
  else
    echo "lrclib-setup: LRCLIB is ready with $name"
  fi
  exit 0
elif [ "${dump_recovered_first:-}" = "$name" ]; then
  # A first load of this dump that a crash cut short is in place, and recovery started LRCLIB on
  # it. Loading it again would redo hours of work, and doctor would count the database it already
  # holds against the space a load needs, so only the wait for its search index is left. The
  # journal is kept at starting until then, so a wait that fails is recovered the same way.
  dump_name=$name
  dump_step starting
  echo "lrclib-setup: $name is already in place from the last load, so it isn't loaded again"
  dump_wait_search
else
  # 2. doctor, before anything is made or fetched
  rc=0
  "${plyrix_cmd[@]}" doctor --lrclib-data "$LRCLIB_DATA" --dump "$name" \
    ${size_args[@]+"${size_args[@]}"} || rc=$?
  [ "$rc" -eq 0 ] || dump_fail "doctor found a problem with LRCLIB_DATA" "$rc"

  dump_build_lrclib

  # 3 and 4. download and check
  dump_download "$name"

  # 5. decompress beside the old database, which stays in service
  dump_unpack "$gz" "$db.staged"

  # In a container the dump is recorded live before LRCLIB has ever opened it, so plyrix first
  # checks, read-only, that the pinned LRCLIB can serve it, as lrclib-update.sh does. A refusal
  # or a failure stops here, and the exit trap removes the staged file.
  if [ "$container" -eq 1 ]; then
    verify_args=("$db.staged" --name "$name")
    # The verify prints nothing until it ends, so say what it is doing first.
    checking="lrclib-setup: checking $name with plyrix lrclib-verify"
    if [ "$quick_check" -eq 1 ]; then
      echo "$checking, which reads the whole database first"
    else
      verify_args+=(--no-quick-check)
      echo "$checking, without quick_check, as LRCLIB_QUICK_CHECK is 0"
    fi
    rc=0
    verified=$("${plyrix_cmd[@]}" lrclib-verify "${verify_args[@]}") || rc=$?
    if [ "$rc" -eq 1 ] && [ "$verified" = refused ]; then
      dump_fail "the pinned LRCLIB can't serve $name, so it wasn't loaded and nothing was changed; its download is kept in dl/ in LRCLIB_DATA"
    fi
    if [ "$rc" -ne 0 ] || ! [[ $verified =~ ^ok\ [0-9]+$ ]]; then
      [ "$rc" -ne 0 ] || rc=1
      dump_fail "plyrix lrclib-verify failed, so $name wasn't loaded and nothing was changed" "$rc"
    fi
  fi

  # 6 and 7. the journaled swap, which waits for the search index and rolls back to an old
  # database on any failure. A first install has no old database, so it keeps the new one in
  # place.
  dump_swap "$name"
fi

if [ "$container" -eq 1 ]; then
  echo "lrclib-setup: $name is loaded; LRCLIB builds its search index when it starts, which can take hours"
else
  echo "lrclib-setup: LRCLIB is ready with $name"
fi
# In a container a record is made only as the state folder's owner (dump_may_record, set by
# dump_init). plyrix may not be configured yet on a first install, so this only has to work when
# it is.
if [ "$dump_may_record" -eq 0 ]; then
  recorded=$(dump_record_elsewhere "$name" live)
elif plyrix_wait "${plyrix_cmd[@]}" lrclib-record "$name" --status live >/dev/null 2>&1; then
  recorded="lrclib-setup: plyrix recorded $name as LRCLIB's live dump, so dump_id needs no setting"
else
  recorded="Once plyrix is configured, run: plyrix lrclib-record $name --status live. Until then, set dump_id to $name (PLYRIX_DUMP_ID, or dump_id in the config file)."
fi
dump_step live
# Setup always keeps the download, and says how to delete it.
dump_cleanup --keep-download
echo "$recorded"
if [ "$container" -eq 1 ]; then
  # $gz is the container's path, which the host doesn't have.
  echo "The download is kept; once LRCLIB is healthy, delete dl/$name in LRCLIB_DATA on the host"
else
  echo "The download is kept; once you're done with it: rm $gz"
fi
