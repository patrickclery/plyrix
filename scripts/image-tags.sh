#!/usr/bin/env bash
# Print the image tags for a release tag, one per line. Only a stable vX.Y.Z is a release tag; it
# gets X.Y.Z, X.Y and the moving tag. Every other tag is refused, a pre-release included, so
# nothing else can move X.Y or the moving tag.
#
# release.yml runs this in verify, before any publish job, and again in image-publish. The shape is
# the one publish-check.sh --release and the workflow's tag trigger accept; tests/test_release.py
# keeps the three in step.
set -euo pipefail

if [[ $# -lt 1 ]]; then
  echo "usage: image-tags.sh vX.Y.Z" >&2
  exit 2
fi
tag=$1
image=ghcr.io/patrickclery/plyrix

if [[ "$tag" =~ ^v([0-9]+)\.([0-9]+)\.([0-9]+)$ ]]; then
  major=${BASH_REMATCH[1]}
  minor=${BASH_REMATCH[2]}
  printf '%s\n' "$image:${tag#v}" "$image:$major.$minor" "$image:latest"
else
  echo "image-tags: $tag is not a vX.Y.Z release tag" >&2
  exit 1
fi
