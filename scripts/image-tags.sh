#!/usr/bin/env bash
# Print the image tags for a release tag, one per line. Only a stable vX.Y.Z is a release tag.
# Every other tag is refused, a pre-release included, so nothing else can move X.Y or the moving
# tag.
#
#   image-tags.sh vX.Y.Z      all three names, which is what verify checks the tag against
#   image-tags.sh vX.Y.Z -    the names this tag may take, given the existing tags on stdin
#
# What each name means. X.Y.Z is the exact version and is always printed, first. X.Y follows the
# highest patch of its line, so it is printed only when no higher X.Y.* exists. The moving tag
# follows the highest stable version, so it is printed last and only when no higher release exists.
# A pushed tag whose release failed still counts as a version: this script reads tag names, not
# what was published.
#
# release.yml runs this in verify, before any publish job, and again in image-publish with the
# repo's tags. The script never asks the network or runs git: the caller pipes the tag list in. The
# shape is the one publish-check.sh --release and the workflow's tag trigger accept;
# tests/test_release.py keeps the three in step.
set -euo pipefail

usage() {
  echo "usage: image-tags.sh vX.Y.Z [-]" >&2
  exit 2
}

if [[ $# -lt 1 || $# -gt 2 ]]; then
  usage
fi
if [[ $# -eq 2 && "$2" != "-" ]]; then
  usage
fi
tag=$1
image=ghcr.io/patrickclery/plyrix

if [[ ! "$tag" =~ ^v([0-9]+)\.([0-9]+)\.([0-9]+)$ ]]; then
  echo "image-tags: $tag is not a vX.Y.Z release tag" >&2
  exit 1
fi
major=${BASH_REMATCH[1]}
minor=${BASH_REMATCH[2]}

patch_highest=$tag
all_highest=$tag
if [[ $# -eq 2 ]]; then
  # Only a full vX.Y.Z line is a release tag: a pre-release, a four-part version or a word is not.
  existing=$(grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' || true)
  all_highest=$(printf '%s\n%s\n' "$existing" "$tag" | grep -E '^v' | sort -V | tail -n 1)
  patch_highest=$(printf '%s\n%s\n' "$existing" "$tag" |
    grep -E "^v${major}\\.${minor}\\.[0-9]+\$" | sort -V | tail -n 1)
fi

printf '%s\n' "$image:${tag#v}"
if [[ "$tag" == "$patch_highest" ]]; then
  printf '%s\n' "$image:$major.$minor"
fi
if [[ "$tag" == "$all_highest" ]]; then
  printf '%s\n' "$image:latest"
fi
