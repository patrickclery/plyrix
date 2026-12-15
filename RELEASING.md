# Releasing plyrix

Releases are cut by hand and published by `.github/workflows/release.yml` when an annotated `vX.Y.Z` tag is pushed. It publishes the sdist and wheel to PyPI by trusted publishing, with attestations, and the `linux/amd64` and `linux/arm64` image to `ghcr.io/patrickclery/plyrix`. The image gets the `X.Y.Z`, `X.Y` and moving `latest` tags. Then the workflow leaves a draft GitHub Release with the notes and both package files, which only people with write access can see. Publishing the draft is the last step of the procedure and is done by hand. LRCLIB's image is never published.

Only a stable `vX.Y.Z` tag is released by this workflow, so `latest` goes on stable tags only. A pre-release tag doesn't start it. `scripts/image-tags.sh` holds the tag rule, and `verify` runs it on the tag, so a tag that script refuses fails before anything is published. `scripts/publish-check.sh --release` accepts the same shape.

The jobs run in this order. `verify`, `dist` and `image-check` run first; `image-check` builds the `amd64` and `arm64` images without pushing, runs the image gate on both (the `arm64` one under QEMU) and scans both with grype. Then the `pypi` approval, then PyPI, then the image, then the draft GitHub Release. If any of the first three fails, nothing after it starts.

The image job pushes the exact `X.Y.Z` first. It then runs the image gate and grype on the published `amd64` and `arm64` images, by digest. Only when all four pass do `X.Y` and `latest` point at that same image index. A published image that fails its gate or scan can be reached by its exact version only.

release-please isn't used yet, because it doesn't update `uv.lock`; that waits on its uv.lock issue.

## The image tag policy

- `X.Y.Z` is the exact version. It is pushed first and checked as published.
- `X.Y` follows the highest patch of its line. A release of `0.1.1` after `0.1.2` exists doesn't move `0.1`.
- `latest` follows the highest stable version. A release of `0.1.5` after `0.2.0` exists doesn't move `latest`.
- A tag that was pushed but whose release never finished still counts as an existing version, so `latest` waits for the next patch. The tag script reads tag names, not what was published.
- Image publishes queue one at a time across tags: `image-publish` has one concurrency group for every tag, and a waiting job isn't cancelled. Even so, push the tag of one release at a time.
- `scripts/image-tags.sh vX.Y.Z -` prints the names a tag may take, with the existing tags on standard input, for example `git tag --list | scripts/image-tags.sh v0.1.1 -`.

## The release candidate

The release candidate is a commit on `main`, never a tag. No rc tag is made or pushed, because the workflow's trigger, `scripts/image-tags.sh` and `scripts/publish-check.sh --release` all refuse anything but a stable `vX.Y.Z`, so an rc tag would start nothing. Rehearse the release on that commit (see below), and tag the same commit.

## Rehearse it locally

The rehearsal needs no tag in this repo and publishes nothing. Do it on the release candidate commit, in a throwaway clone with a throwaway local `origin`:

1. Create an annotated `vX.Y.Z` tag there and run `scripts/publish-check.sh --release vX.Y.Z`, with `PLYRIX_DENY_LIST` pointing at the maintainer's private list.
2. Run `uv build` and `uvx twine==7.0.0 check --strict dist/*`, then install the wheel and the sdist into clean environments and run `plyrix --version` in each.
3. Build the `linux/amd64` and `linux/arm64` images, run the image gate on both (the `arm64` one under QEMU), and scan both the way the Re-pinning section below shows.
4. Build both architectures once with provenance and SBOM to a local archive, as the publish job does after PyPI has published.
5. Run the compose install gate: `PLYRIX_COMPOSE_GATE=<scratch folder> uv run pytest tests/gates/test_compose_install.py -m compose_install`.
6. Check that the licence statement in the README still matches its sources.

The real repo gets no tag from any of this.

## Before the first release

Do this once, close to the tag, because a pending publisher doesn't reserve the project name.

1. On PyPI, add a pending trusted publisher with project `plyrix`, owner `patrickclery`, repository `plyrix`, workflow `release.yml` and environment `pypi`.
2. Check that the `pypi` environment exists with a required reviewer: `gh api repos/patrickclery/plyrix/environments/pypi`.

## Steps

1. Start on `main`, up to date, with CI green. Tag from a clean checkout of the release commit. When the main checkout isn't clean (a moved submodule pointer counts), use a linked worktree at that commit: `git worktree add --detach ../plyrix-release COMMIT`.
2. For a later release, bump the version with `uv version --bump patch` or `uv version --bump minor`, then set the same version in `src/plyrix/__init__.py`, in the image tag in `compose.yaml` (the `x-plyrix-image` line), and in the Quickstart's two raw URLs in README (`v` plus the version), which `test_the_quickstart_fetches_the_release_files` checks. The first release is v0.1.0, which is already the version, so it needs no bump.
3. Run `uv lock`, then commit with the message `chore(release): vX.Y.Z`.
4. Dry run on `main`: `gh workflow run release.yml --ref main`. Check that `verify`, `dist` and `image-check` pass and that `pypi`, `image-publish` and `github-release` are skipped. A run started by hand never publishes.
5. Create an annotated tag whose message is the release notes: `git tag -a vX.Y.Z`. The notes hold no lyrics, and only numbers from the measured allow-list in `scripts/check_public_text.py`, each with its source.
6. Run `scripts/publish-check.sh --release vX.Y.Z`. It runs the full gate, checks the tag is annotated and at HEAD, that its version matches `pyproject.toml`, `plyrix.__version__` and `compose.yaml`, that `uv lock --check` passes and that the tag isn't on `origin` yet.
7. Push the tag only, and one release's tag at a time: `git push origin vX.Y.Z`. The push starts the workflow and approves nothing after it: the `pypi` deployment waits for the maintainer, and the GitHub Release is left as a draft.
8. Approve the `pypi` deployment in the Actions run. The `pypi` environment needs the maintainer's review, so nothing is published before it.
9. Check that PyPI has the sdist and wheel, that GHCR has both architectures (`docker buildx imagetools inspect ghcr.io/patrickclery/plyrix:X.Y.Z`, signed in), and that the draft GitHub Release exists with the notes and both package files. Read it on the repository's Releases page.
10. First release only: read the package's visibility with the signed-in API before judging an anonymous pull, because a missing package and a private one both answer 403: `gh api users/patrickclery/packages/container/plyrix --jq .visibility`. When it says `private`, make it public in the package's settings page. This can't be undone.
11. Check without a login. Point `DOCKER_CONFIG` at an empty folder, run `docker buildx imagetools inspect ghcr.io/patrickclery/plyrix:X.Y.Z`, then pull each architecture with `docker pull --platform linux/amd64 ghcr.io/patrickclery/plyrix:X.Y.Z` and `docker pull --platform linux/arm64 ghcr.io/patrickclery/plyrix:X.Y.Z`. Install the package from PyPI into a clean environment and run `plyrix --version`.
12. Publish the draft, by hand, as the last step: `gh release edit vX.Y.Z --draft=false`, with `--latest=false` added when a higher version is already out. Then check that the Release page opens without a login and holds both package files.

## If a release fails

A version is never reused, and a pushed tag is never moved or deleted.

- Before PyPI published: fix the cause on `main` and release the next patch, or re-run the failed jobs of the run when the cause was outside the repo, such as a registry outage.
- After PyPI published: re-running the failed jobs of the same run is fine when nothing in the commit has to change. Otherwise fix forward: fix the cause on `main` and release the next patch version, such as v0.1.1 after a failed v0.1.0.
- When the `github-release` job failed half way, delete the draft it left before that job runs again, or there are two drafts: `gh release delete vX.Y.Z`. That leaves the tag alone.

A tag whose release failed still counts as an existing version for the image tags, so `latest` waits for the next patch.

## Re-pinning the base image

The `Dockerfile` pins `python:3.14-slim-trixie` by digest. Dependabot proposes tag bumps, not digest refreshes, so a new digest is a hand step, needed when `image-check` or the CI `image` job reports a fixed High vulnerability in the base.

1. Read the current digest: `docker buildx imagetools inspect python:3.14-slim-trixie`.
2. Replace the digest in the three `FROM` lines of the `Dockerfile`.
3. Rebuild: `docker build -t plyrix:local .`.
4. Scan it the way CI does, with grype v0.118.0, which is the version CI's scan action uses, and the repo's `.grype.yaml` mounted and passed by `-c`: `docker run --rm -v /var/run/docker.sock:/var/run/docker.sock -v "$PWD/.grype.yaml:/grype.yaml:ro" anchore/grype:v0.118.0 -c /grype.yaml plyrix:local --only-fixed --fail-on high`.
5. Commit the `Dockerfile` change, then run the dry run from step 4 above.
