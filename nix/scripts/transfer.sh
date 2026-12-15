#!/usr/bin/env bash
# Only authenticated writes. The caller verifies every object via anonymous HTTPS.
set -euo pipefail
# shellcheck source=/dev/null
source "$(dirname "$0")/oss-lib.sh"
provider="$1" key="$2" file="${3:-}"
case "$provider" in
cn-oss)
  case "$key" in
  v1/objects/*) put_object "$key" "$file" application/octet-stream 'public, max-age=31536000, immutable' 1 ;;
  v1/snapshots/*) put_object "$key" "$file" application/json 'public, max-age=31536000, immutable' 1 ;;
  *) put_object "$key" "$file" application/json no-cache 0 ;;
  esac
  ;;
global-github)
  tag="${key%%/*}"
  repo="${GITHUB_REPOSITORY:?}"
  if gh release view "$tag" --repo "$repo" >/dev/null 2>&1; then
    gh release upload "$tag" --repo "$repo" "$file"
  else
    gh release create "$tag" --repo "$repo" --target "${GITHUB_SHA:?}" --prerelease --title "$tag" --notes "Immutable ECOS component" "$file"
  fi
  ;;
cn-cnb | delete-cnb)
  # Adapter for the operator's CNB release asset gateway (create-only PUT).
  args=(--upload-file "$file" -H 'If-None-Match: *')
  if [[ $provider == delete-cnb ]]; then args=(-X DELETE); fi
  curl --proto '=https' -fsS -H "Authorization: Bearer ${CNB_TOKEN:?}" "${args[@]}" "${CNB_WRITE_BASE:?}/$key"
  ;;
*)
  echo "pre-stage additional providers before publishing" >&2
  exit 1
  ;;
esac
