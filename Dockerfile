# plyrix's image. Build it locally with `docker compose build plyrix`. Released images are built by
# .github/workflows/release.yml and published at ghcr.io/patrickclery/plyrix; LRCLIB's image is
# never published.
#
# Every base image is pinned by digest and supercronic by sha256 per architecture. There is no
# syntax line, as that would pull an unpinned frontend image. The build context is the allow-list
# in .dockerignore, and every COPY below names its paths.

FROM astral/uv:0.13.14@sha256:c27ad011934a5ce853963fef628d402706dac38f6621bf9ccdae416e8fb225e8 AS uv

FROM python:3.14-slim-trixie@sha256:38252129834048ebaf378a26f982717f92dc6328708291e8638eb3d9c5940e58 AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/plyrix \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /src
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
# The venv is made at /opt/plyrix, where it runs, as a venv copied from another path keeps that
# path in its scripts' shebangs.
RUN uv sync --locked --no-dev --no-editable --python /usr/local/bin/python3

# supercronic is fetched and checksummed in its own stage. The runtime's curl is for the dump setup.
FROM python:3.14-slim-trixie@sha256:38252129834048ebaf378a26f982717f92dc6328708291e8638eb3d9c5940e58 AS fetch
ARG TARGETARCH
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*
RUN set -eu; \
    case "$TARGETARCH" in \
      amd64) sum=cc232108374e8e2b537045f2d5eaa1229f619db314c3ba6a14d38b35dc0aa123 ;; \
      arm64) sum=4ae22576a78223d8ccdf5f3b3660a5cbb5288416bf0ca96afc4a36d195932b94 ;; \
      *) echo "no supercronic checksum for $TARGETARCH" >&2; exit 1 ;; \
    esac; \
    curl -fsSLo /supercronic "https://github.com/aptible/supercronic/releases/download/v0.2.51/supercronic-linux-$TARGETARCH"; \
    echo "$sum  /supercronic" | sha256sum -c -; \
    chmod 0755 /supercronic

FROM python:3.14-slim-trixie@sha256:38252129834048ebaf378a26f982717f92dc6328708291e8638eb3d9c5940e58
# tini is PID 1: it forwards signals to plyrix and reaps zombies, and supercronic reaps only as PID 1.
# curl is for the dump setup below; bash, gzip and flock are already in the base image.
RUN apt-get update \
 && apt-get -y upgrade \
 && apt-get install -y --no-install-recommends tini curl \
 && rm -rf /var/lib/apt/lists/*
COPY --from=fetch /supercronic /usr/local/bin/supercronic
COPY --from=build /opt/plyrix /opt/plyrix
RUN mkdir -p /config /state \
 && chown 1000:1000 /config /state
ENV PATH=/opt/plyrix/bin:$PATH \
    XDG_CONFIG_HOME=/config \
    XDG_STATE_HOME=/state \
    CRON_SCHEDULE=@daily
COPY --chmod=0755 docker/entrypoint.sh /usr/local/bin/plyrix-entrypoint
# The dump setup that compose's lrclib-setup service runs. It is root-owned, so the user the
# container runs as can run it and can't change it. lib/ sits beside the script because the script
# sources it by a path relative to itself.
COPY --chmod=0755 scripts/lrclib-setup.sh /opt/plyrix-setup/lrclib-setup.sh
COPY --chmod=0644 scripts/lib/lrclib-dump.sh /opt/plyrix-setup/lib/lrclib-dump.sh
# COPY --chmod also sets the mode of the folder it creates, which would leave lib/ unreadable.
RUN chmod 0755 /opt/plyrix-setup /opt/plyrix-setup/lib
# No user-switching logic; compose's user: runs it as another uid.
USER 1000:1000
ENTRYPOINT ["/usr/bin/tini", "--", "plyrix-entrypoint"]
