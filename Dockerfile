# plyrix's image. Build it locally with `docker compose build plyrix`. Released images are built by
# .github/workflows/release.yml and published at ghcr.io/patrickclery/plyrix; LRCLIB's image is
# never published.
#
# Every base image is pinned by digest and supercronic by sha256 per architecture. There is no
# syntax line, as that would pull an unpinned frontend image. The build context is the allow-list
# in .dockerignore, and every COPY below names its paths.

FROM astral/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f AS uv

FROM python:3.14-slim-trixie@sha256:9aaa474097d094040649f2162a627c0049b408f52138d980916788d80f04802f AS build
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

# supercronic is fetched in its own stage, so curl stays out of the runtime image.
FROM python:3.14-slim-trixie@sha256:9aaa474097d094040649f2162a627c0049b408f52138d980916788d80f04802f AS fetch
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

FROM python:3.14-slim-trixie@sha256:9aaa474097d094040649f2162a627c0049b408f52138d980916788d80f04802f
# tini is PID 1: plyrix installs no SIGTERM handler, and supercronic reaps only as PID 1.
# zlib1g is upgraded from trixie-security, as the pinned base still has the build grype fails on
# (CVE-2026-76844, CVE-2026-85091); drop the upgrade once a base digest carries +deb13u1.
RUN apt-get update \
 && apt-get install -y --no-install-recommends tini \
 && apt-get install -y --only-upgrade zlib1g \
 && rm -rf /var/lib/apt/lists/*
COPY --from=fetch /supercronic /usr/local/bin/supercronic
COPY --from=build /opt/plyrix /opt/plyrix
RUN mkdir -p /config /state \
 && chown 1000:1000 /config /state
ENV PATH=/opt/plyrix/bin:$PATH \
    XDG_CONFIG_HOME=/config \
    XDG_STATE_HOME=/state \
    CRON_SCHEDULE=@weekly
COPY --chmod=0755 docker/entrypoint.sh /usr/local/bin/plyrix-entrypoint
# No user-switching logic; compose's user: runs it as another uid.
USER 1000:1000
ENTRYPOINT ["/usr/bin/tini", "--", "plyrix-entrypoint"]
