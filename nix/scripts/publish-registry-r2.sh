#!/usr/bin/env bash
# Publish the tool registry as a mutable Cloudflare R2 object, mirroring the
# installers/ecc/latest pattern: overwrite the key, then verify the
# anonymous read serves the same bytes.
set -euo pipefail

: "${R2_ACCESS_KEY_ID:?}"
: "${R2_ACCESS_KEY_SECRET:?}"
# Bucket coordinates are deployment configuration, not code: CI injects them
# from repository secrets. R2_ENDPOINT is the full account endpoint URL.
: "${R2_BUCKET:?}"
: "${R2_ENDPOINT:?}"
: "${R2_PUBLIC_BASE:?}"

if [[ $# -gt 1 ]]; then
  echo "usage: publish-registry-r2 [tool-registry.json]" >&2
  exit 1
elif [[ $# -eq 1 ]]; then
  registry="$1"
  if [[ ! -f $registry ]]; then
    echo "registry file not found: $registry" >&2
    exit 1
  fi
elif [[ -n ${TOOL_REGISTRY:-} ]]; then
  registry="$TOOL_REGISTRY"
else
  echo "usage: publish-registry-r2 [tool-registry.json]" >&2
  exit 1
fi

key="tools/registry.json"
public_base="${R2_PUBLIC_BASE%/}"

workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT

# The artifact and source mapping must originate from the same checkout.
cmp "$TOOL_REGISTRY" "$registry"
jq -r '.[] | [.key, .url, .sha256, .size] | @tsv' "$FRONTEND_ASSETS" >"$workdir/assets"
while IFS=$'\t' read -r object source digest size; do
  public="${public_base}/${object}"
  file="$workdir/asset"
  # Probe the origin before any public read to avoid caching a 404.
  rc=0
  object_exists "$object" || rc=$?
  case "$rc" in
  0) ;;
  1)
    fetched=0
    # Reuse the pre-v1 frozen pool before consulting mutable upstream tags.
    if [[ $object == v1/objects/sha256/*-latest.tar.gz ]]; then
      legacy_key="tools/assets/$digest/${object##*/}"
      legacy_rc=0
      object_exists "$legacy_key" || legacy_rc=$?
      case "$legacy_rc" in
      0)
        _r2_fetch_public "${public_base}/${legacy_key}" "$file"
        fetched=1
        ;;
      1) ;;
      *) exit "$legacy_rc" ;;
      esac
    fi
    if ((fetched == 0)); then
      curl -fsSL -A "ecos-installer/1.0" --retry 3 \
        --connect-timeout "${R2_CONNECT_TIMEOUT:-30}" \
        --speed-time "${R2_SPEED_TIME:-60}" --speed-limit "${R2_SPEED_LIMIT:-1024}" \
        "$source" -o "$file"
    fi
    echo "$digest  $file" | sha256sum --check --status
    test "$(stat -c %s "$file")" = "$size"
    # A competing create is safe only if the public bytes agree.
    put_rc=0
    put_object "$object" "$file" application/octet-stream 'public, max-age=31536000, immutable' 1 || put_rc=$?
    if ((put_rc != 0 && put_rc != 3)); then exit "$put_rc"; fi
    ;;
  *) exit "$rc" ;;
  esac
  _r2_fetch_public "$public" "$file"
  echo "$digest  $file" | sha256sum --check --status
  test "$(stat -c %s "$file")" = "$size"
done <"$workdir/assets"

# Reject a divergent legacy release mirror before making the registry visible.
# The CNB mirror is disabled; missing upstream CNB releases are tolerated, but
# any reachable copy still has to match the registry exactly.
jq -r '.. | objects | select(.cnb_url?) | [.cnb_url, .sha256, .size] | @tsv' "$registry" >"$workdir/mirrors"
while IFS=$'\t' read -r url digest size; do
  mirror_status="$(curl -sSL -A "ecos-installer/1.0" --retry 3 \
    --connect-timeout "${R2_CONNECT_TIMEOUT:-30}" \
    --speed-time "${R2_SPEED_TIME:-60}" --speed-limit "${R2_SPEED_LIMIT:-1024}" \
    --output "$workdir/mirror" --write-out '%{http_code}' "$url")"
  case "$mirror_status" in
  404)
    echo "warning: CNB mirror $url is missing; skipping verification" >&2
    continue
    ;;
  200) ;;
  *)
    echo "reading CNB mirror $url failed: HTTP $mirror_status" >&2
    exit 1
    ;;
  esac
  echo "$digest  $workdir/mirror" | sha256sum --check --status
  test "$(stat -c %s "$workdir/mirror")" = "$size"
done <"$workdir/mirrors"

put_object "$key" "$registry" "application/json" "no-cache" 0

# Compare exact bytes: routing a body through a shell variable strips the
# trailing newline and would break the equality check.
_r2_fetch_public "${public_base}/${key}" "$workdir/anon"
if ! cmp -s "$registry" "$workdir/anon"; then
  echo "anonymous read of $key did not match" >&2
  exit 1
fi
echo "published ${public_base}/${key}"
