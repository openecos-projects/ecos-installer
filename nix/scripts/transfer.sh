#!/usr/bin/env bash
# Authenticated transfers to Cloudflare R2, GitHub Releases, and CNB. The
# caller verifies every object via anonymous HTTPS.
set -euo pipefail
# shellcheck source=/dev/null
source "$(dirname "$0")/r2-lib.sh"

put_immutable() {
  local key="$1" file="$2" content_type="$3" rc=0 existing=""
  object_exists "$key" || rc=$?
  case "$rc" in
  0) return 0 ;;
  1)
    rc=0
    put_object "$key" "$file" "$content_type" 'public, max-age=31536000, immutable' 1 || rc=$?
    if ((rc == 3)); then
      (
        existing="$(mktemp)" || exit 1
        trap 'rm -f "$existing"' EXIT
        trap 'exit 130' INT
        trap 'exit 143' TERM
        get_signed "$key" "$existing" || exit 1
        if ! cmp -s "$file" "$existing"; then
          echo "R2 immutable object $key already exists with different bytes" >&2
          exit 1
        fi
      )
      return $?
    fi
    return "$rc"
    ;;
  *) return "$rc" ;;
  esac
}

provider="$1" key="$2" file="${3:-}"
case "$provider" in
# cn-oss is the stable signed mirror id; its backing store is Cloudflare R2.
cn-oss-get)
  get_signed "$key" "$file"
  ;;
cn-oss | cn-oss-create)
  forbid=0
  if [[ $provider == cn-oss-create ]]; then forbid=1; fi
  case "$key" in
  v1/bootstrap/*.sha256) put_object "$key" "$file" text/plain no-cache "$forbid" ;;
  v1/bootstrap/*) put_object "$key" "$file" application/octet-stream no-cache "$forbid" ;;
  v1/objects/*) put_immutable "$key" "$file" application/octet-stream ;;
  v1/snapshots/*) put_immutable "$key" "$file" application/json ;;
  *) put_object "$key" "$file" application/json no-cache "$forbid" ;;
  esac
  ;;
cn-oss-exists)
  rc=0
  object_exists "$key" || rc=$?
  exit "$rc"
  ;;
global-github)
  tag="${key%%/*}"
  asset="${key#*/}"
  if [[ -z $tag || -z $asset || $asset == "$key" || $asset == */* ]]; then
    echo "Invalid GitHub release key: $key" >&2
    exit 1
  fi
  repo="${GITHUB_REPOSITORY:?}"
  if assets_json="$(gh release view "$tag" --repo "$repo" --json assets 2>&1)"; then
    starter_urls="$(python3 -c '
import json
import re
import sys

asset, repo = sys.argv[1:]
assets = json.load(sys.stdin).get("assets") or []
matches = [a for a in assets if isinstance(a, dict) and a.get("name") == asset]
if any(a.get("state", "uploaded") == "uploaded" for a in matches):
    print("uploaded")
    sys.exit(0)

prefix = f"https://api.github.com/repos/{repo}/releases/assets/"
for match in matches:
    url = match.get("apiUrl")
    if (match.get("state") != "starter" or not isinstance(url, str)
            or not re.fullmatch(re.escape(prefix) + r"[0-9]+", url)):
        sys.exit(f"Refusing to delete GitHub asset {asset}: unexpected state or invalid apiUrl")
print("\n".join(a["apiUrl"] for a in matches))
' "$asset" "$repo" <<<"$assets_json")"
    if [[ $starter_urls == uploaded ]]; then
      echo "GitHub asset $key already uploaded, verifying by readback" >&2
      exit 0
    fi
    if [[ -n $starter_urls ]]; then
      while IFS= read -r api_url; do
        echo "Deleting incomplete GitHub asset $key ($api_url)" >&2
        gh api -X DELETE "$api_url"
      done <<<"$starter_urls"
    fi
    gh release upload "$tag" --repo "$repo" "$file"
  elif [[ $assets_json == *"release not found"* || $assets_json == *"HTTP 404"* || $assets_json == *"Not Found"* ]]; then
    gh release create "$tag" --repo "$repo" --target "${GITHUB_SHA:?}" --prerelease --title "$tag" --notes "Immutable ECOS component" "$file"
  else
    printf '%s\n' "$assets_json" >&2
    exit 1
  fi
  ;;
cn-cnb)
  if [[ -n ${CNB_WRITE_BASE:-} ]]; then
    # Optional custom gateway override (create-only PUT).
    curl --proto '=https' -fsS -H "Authorization: Bearer ${CNB_TOKEN:?}" --upload-file "$file" -H 'If-None-Match: *' "${CNB_WRITE_BASE}/$key"
  else
    # Default: direct CNB Release OpenAPI (two-step presigned upload + confirm).
    python3 "$(dirname "$0")/cnb_api.py" upload "$key" "$file"
  fi
  ;;
delete-cnb)
  if [[ -n ${CNB_WRITE_BASE:-} ]]; then
    curl --proto '=https' -fsS -H "Authorization: Bearer ${CNB_TOKEN:?}" -X DELETE "${CNB_WRITE_BASE}/$key"
  else
    python3 "$(dirname "$0")/cnb_api.py" delete "$key"
  fi
  ;;
*)
  echo "pre-stage additional providers before publishing" >&2
  exit 1
  ;;
esac
