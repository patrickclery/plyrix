# Releasing plyrix

Releases are cut by hand and published by `.github/workflows/release.yml` when an annotated `vX.Y.Z` tag is pushed. It publishes the sdist and wheel to PyPI by trusted publishing, with attestations, and the `linux/amd64` and `linux/arm64` image to `ghcr.io/patrickclery/plyrix`. The image gets the `X.Y.Z`, `X.Y` and moving `latest` tags. Then the workflow creates the GitHub Release. LRCLIB's image is never published.

Only a stable `vX.Y.Z` tag is released by this workflow, so `latest` goes on stable tags only. A pre-release tag doesn't start it. `scripts/image-tags.sh` holds the tag rule, and `verify` runs it on the tag, so a tag that script refuses fails before anything is published. `scripts/publish-check.sh --release` accepts the same shape.

The jobs run in this order. `verify`, `dist` and `image-check` run first; `image-check` builds the `amd64` and `arm64` images without pushing, runs the image gate on both (the `arm64` one under QEMU) and scans both with grype. Then the `pypi` approval, then PyPI, then the image, then the GitHub Release. If any of the first three fails, nothing after it starts.

release-please isn't used yet, because it doesn't update `uv.lock`; that waits on its uv.lock issue.

## Steps

1. Start on `main`, up to date, with CI green.
2. For a later release, bump the version with `uv version --bump patch` or `uv version --bump minor`, then set the same version in `src/plyrix/__init__.py`, in the image tag in `compose.yaml` (the `x-plyrix-image` line), and in the Quickstart's two raw URLs in README (`v` plus the version), which `test_the_quickstart_fetches_the_release_files` checks. The first release is v0.1.0, which is already the version, so it needs no bump.
3. Run `uv lock`, then commit with the message `chore(release): vX.Y.Z`.
4. Dry run on `main`: `gh workflow run release.yml --ref main`. Check that `verify`, `dist` and `image-check` pass and that `pypi`, `image-publish` and `github-release` are skipped. A run started by hand never publishes.
5. Create an annotated tag whose message is the release notes: `git tag -a vX.Y.Z`. The notes hold no lyrics, and only numbers from the measured allow-list in `scripts/check_public_text.py`, each with its source.
6. Run `scripts/publish-check.sh --release vX.Y.Z`. It runs the full gate, checks the tag is annotated and at HEAD, that its version matches `pyproject.toml`, `plyrix.__version__` and `compose.yaml`, that `uv lock --check` passes and that the tag isn't on `origin` yet.
7. Push the tag only: `git push origin vX.Y.Z`.
8. Approve the `pypi` deployment in the Actions run. The `pypi` environment needs the maintainer's review, so nothing is published before it. Before the first tag, check that the environment exists with a required reviewer: `gh api repos/patrickclery/plyrix/environments/pypi`.
9. Check that PyPI has the sdist and wheel, that GHCR has both architectures, and that the GitHub Release exists with the notes.

## Re-pinning the base image

The `Dockerfile` pins `python:3.14-slim-trixie` by digest. Dependabot proposes tag bumps, not digest refreshes, so a new digest is a hand step, needed when `image-check` or the CI `image` job reports a fixed High vulnerability in the base.

1. Read the current digest: `docker buildx imagetools inspect python:3.14-slim-trixie`.
2. Replace the digest in the three `FROM` lines of the `Dockerfile`.
3. Rebuild: `docker build -t plyrix:local .`.
4. Scan it the way CI does, with grype `--only-fixed --fail-on high`, for example `docker run --rm -v /var/run/docker.sock:/var/run/docker.sock anchore/grype:v0.122.1 plyrix:local --only-fixed --fail-on high`.
5. Commit the `Dockerfile` change, then run the dry run from step 4 above.
