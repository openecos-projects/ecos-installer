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
  status="$(curl -sSL -A "ecos-installer/1.0" -o "$file" -w '%{http_code}' "$public")"
  case "$status" in
  200) ;;
  404)
    # Reuse the pre-v1 frozen pool before consulting mutable upstream tags.
    if [[ $object == v1/objects/sha256/*-latest.tar.gz ]]; then
      legacy="${public_base}/tools/assets/$digest/${object##*/}"
      status="$(curl -sSL -A "ecos-installer/1.0" -o "$file" -w '%{http_code}' "$legacy")"
      [[ $status == 404 || $status == 200 ]] || exit 1
    fi
    if [[ $status == 404 ]]; then curl -fsSL -A "ecos-installer/1.0" --retry 3 "$source" -o "$file"; fi
    echo "$digest  $file" | sha256sum --check --status
    test "$(stat -c %s "$file")" = "$size"
    # An overlapping or retried upload is safe if the public bytes agree.
    if ! put_object "$object" "$file" application/octet-stream 'public, max-age=31536000, immutable' 1; then
      echo "checking existing object at $public" >&2
    fi
    curl -fsSL -A "ecos-installer/1.0" --retry 3 "$public" -o "$file"
    ;;
  *)
    echo "reading $public failed: HTTP $status" >&2
    exit 1
    ;;
  esac
  echo "$digest  $file" | sha256sum --check --status
  test "$(stat -c %s "$file")" = "$size"
done <"$workdir/assets"

# Reject a divergent legacy release mirror before making the registry visible.
# The legacy CNB git archive is confined to upstream-registry.
jq -r '.. | objects | select(.cnb_url?) | [.cnb_url, .sha256, .size] | @tsv' "$registry" >"$workdir/mirrors"
while IFS=$'\t' read -r url digest size; do
  curl -fsSL -A "ecos-installer/1.0" --retry 3 "$url" -o "$workdir/mirror"
  echo "$digest  $workdir/mirror" | sha256sum --check --status
  test "$(stat -c %s "$workdir/mirror")" = "$size"
done <"$workdir/mirrors"

put_object "$key" "$registry" "application/json" "no-cache" 0

# Compare exact bytes: routing a body through a shell variable strips the
# trailing newline and would break the equality check.
curl -fsS -A "ecos-installer/1.0" "${public_base}/${key}" -o "$workdir/anon"
if ! cmp -s "$registry" "$workdir/anon"; then
  echo "anonymous read of $key did not match" >&2
  exit 1
fi
echo "published ${public_base}/${key}"
