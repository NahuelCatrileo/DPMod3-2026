#!/usr/bin/env bash
set -euo pipefail

tag="${IMAGE:?}:sha-${GITHUB_SHA:?}"
if digest="$(docker buildx imagetools inspect "$tag" --format '{{.Manifest.Digest}}' 2>&1)"; then
  [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]
  printf '%s\n' "$digest"
elif [[ "$digest" != "ERROR: $tag: not found" ]]; then
  printf '%s\n' "$digest" >&2
  exit 1
fi
