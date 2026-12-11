#!/usr/bin/env bash
# Print the image tags for a release tag, one per line. A stable vX.Y.Z gets X.Y.Z, X.Y and the
# moving tag; any other version gets its exact tag only, so a pre-release never moves X.Y or it.
set -euo pipefail

if [[ $# -lt 1 ]]; then
  echo "usage: image-tags.sh vX.Y.Z" >&2
  exit 2
fi
tag=$1
image=ghcr.io/patrickclery/plyrix
version=${tag#v}

if [[ "$tag" != v* ]]; then
  echo "image-tags: $tag is not a release tag" >&2
  exit 1
elif [[ "$version" =~ ^([0-9]+)\.([0-9]+)\.[0-9]+$ ]]; then
  printf '%s\n' "$image:$version" "$image:${BASH_REMATCH[1]}.${BASH_REMATCH[2]}" "$image:latest"
elif [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+-[0-9A-Za-z.-]+$ ]]; then
  printf '%s\n' "$image:$version"
else
  echo "image-tags: $tag is not a release tag" >&2
  exit 1
fi
