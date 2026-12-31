#!/usr/bin/env bash
set -euo pipefail

: "${R2_ACCESS_KEY_ID:?}"
: "${R2_ACCESS_KEY_SECRET:?}"
: "${PUBLISH_DECIDE:?}"
# Bucket coordinates are deployment configuration, not code: CI injects them
# from repository secrets. R2_ENDPOINT is the full account endpoint URL.
: "${R2_BUCKET:?}"
: "${R2_ENDPOINT:?}"
: "${R2_PUBLIC_BASE:?}"

arg="${1:-}"
if [[ -n $arg && -f $arg ]]; then
  installer="$arg"
elif [[ -n ${ECC_INSTALLER:-} ]]; then
  installer="$ECC_INSTALLER"
else
  echo "usage: publish-r2 [ecc-installer.sh|v<tag>]" >&2
  exit 1
fi
# decide-cli.nix reads the candidate through an absolute Nix path
# (/. + candidateFile), so the installer path must be absolute no matter how
# it was passed in (the workflow passes artifact/ecc-installer.sh).
installer="$(realpath "$installer")"

version="$(sed -n 's/^ECC_VERSION="\(.*\)"/\1/p' "$installer" | head -n1)"
tag="v${version}"
if [[ $arg == v* && $arg != "$tag" ]]; then
  echo "tag $arg does not match installer $tag" >&2
  exit 1
fi

revision="$(sed -n 's/^INSTALLER_REVISION="\([0-9]*\)"/\1/p' "$installer")"
[[ $revision =~ ^[1-9][0-9]*$ ]] || {
  echo "invalid installer revision" >&2
  exit 1
}
"$PUBLISH_DECIDE" "" "$installer" >/dev/null
versioned="installers/ecc/${tag}/r${revision}/ecc-installer.sh"
latest="installers/ecc/latest/ecc-installer.sh"
public_base="${R2_PUBLIC_BASE%/}"

workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT

# Compare exact bytes: routing a body through a shell variable strips the
# trailing newline and would break every equality check below.
rc=0
put_object "$versioned" "$installer" "text/x-sh" "public, max-age=31536000, immutable" 1 || rc=$?
if ((rc == 3)); then
  get_signed "$versioned" "$workdir/existing"
  if ! cmp -s "$installer" "$workdir/existing"; then
    echo "refusing to overwrite $versioned with different bytes" >&2
    exit 1
  fi
elif ((rc != 0)); then
  exit "$rc"
fi

_r2_fetch_public "${public_base}/${versioned}" "$workdir/anon-versioned"
if ! cmp -s "$installer" "$workdir/anon-versioned"; then
  echo "anonymous read of $versioned did not match" >&2
  exit 1
fi

current_file="$workdir/current"
# A public miss before the first upload can cache a 404 at the edge.
rc=0
object_exists "$latest" || rc=$?
case "$rc" in
0)
  get_signed "$latest" "$current_file"
  decision="$("$PUBLISH_DECIDE" "$current_file" "$installer")"
  ;;
1) decision="$("$PUBLISH_DECIDE" "" "$installer")" ;;
*) exit "$rc" ;;
esac

case "$decision" in
advance)
  put_object "$latest" "$installer" "text/x-sh" "no-cache" 0
  expected_latest="$installer"
  action=advanced
  ;;
keep)
  expected_latest="$current_file"
  action=kept
  ;;
*)
  echo "publication rejected: ${decision:-empty}" >&2
  exit 1
  ;;
esac

_r2_fetch_public "${public_base}/${latest}" "$workdir/anon-latest"
if ! cmp -s "$expected_latest" "$workdir/anon-latest"; then
  echo "anonymous read of latest did not match" >&2
  exit 1
fi
echo "published $versioned (latest $action)"
