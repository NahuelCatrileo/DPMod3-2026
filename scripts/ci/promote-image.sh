#!/usr/bin/env bash
set -euo pipefail

[[ "$DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]]
ref="$IMAGE@$DIGEST"
commit_tag="$IMAGE:sha-$GITHUB_SHA"
existing="$(bash scripts/ci/commit-digest.sh)"
if [[ -z "$existing" ]]; then
  docker buildx imagetools create --tag "$commit_tag" "$ref"
fi
test "$(bash scripts/ci/commit-digest.sh)" = "$DIGEST"
printf 'Verified commit image: `%s` → `%s`\n' "$commit_tag" "$DIGEST" >> "$GITHUB_STEP_SUMMARY"

tip="$(gh api "repos/$GITHUB_REPOSITORY/git/ref/heads/dev" --jq .object.sha)"
if [[ "$tip" != "$GITHUB_SHA" ]]; then
  printf 'Shared tag unchanged. Current dev tip: `%s`.\n' "$tip" >> "$GITHUB_STEP_SUMMARY"
  exit 0
fi
docker buildx imagetools create --tag "$IMAGE:develop" "$ref"
test "$(docker buildx imagetools inspect "$IMAGE:develop" --format '{{.Manifest.Digest}}')" = "$DIGEST"
printf 'Shared tag: `%s:develop` → `%s`\n' "$IMAGE" "$DIGEST" >> "$GITHUB_STEP_SUMMARY"
