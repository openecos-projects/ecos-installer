# Assemble the installer-locked ICS55 main tree and its verified 9T release packages.

# Extract with the installer's extract_archive semantics: no ownership or
# permission preservation, and only regular files, dirs, and symlinks
# afterwards (reject_unexpected_types).
nightly_pdk_extract() {
  local archive="$1" dest="$2"
  mkdir -p "$dest"
  case "$archive" in
  *.tar.bz2) tar --no-same-owner --no-same-permissions -xjf "$archive" -C "$dest" ;;
  *) tar --no-same-owner --no-same-permissions -xf "$archive" -C "$dest" ;;
  esac || nightly_die "extract failed: ${archive}"
  local unexpected
  unexpected="$(find "$dest" \( ! -type f ! -type d ! -type l \) -print)"
  [ -z "$unexpected" ] ||
    nightly_die "unexpected filesystem object types after extraction under ${dest}: ${unexpected}"
}

nightly_recipe_pdk() (
  tool=pdk
  : "${NIGHTLY_ASSETS_DIR:?}"
  : "${NIGHTLY_PDK_MANIFEST:?}"
  workdir="$(mktemp -d)"
  # Cleanup is best-effort: a leftover workdir must not fail a green run.
  trap 'rm -rf "$workdir" 2>/dev/null || nightly_log "warning: could not clean $workdir"' EXIT

  commit="$(jq -er '.version' "$NIGHTLY_PDK_MANIFEST")"
  version="$commit"

  # Snapshot layers are verified and frozen by nix/scripts/pdk.py.
  if [[ ${NIGHTLY_BUNDLE:-0} != 1 ]]; then
    nightly_record_built "$tool" "$commit" "$version"
    exit 0
  fi
  if ! nightly_tool_should_build "$tool" "$commit"; then
    exit 0
  fi
  nightly_log "assembling ICS55 PDK ${version} (${commit})"

  base_url="$(jq -er '.base.url' "$NIGHTLY_PDK_MANIFEST")"
  top_expected="$(jq -er '.base.stripPrefix' "$NIGHTLY_PDK_MANIFEST")"
  curl -fsSL --retry 3 --retry-delay 5 "$base_url" -o "$workdir/base.tar.gz"
  echo "$(jq -er '.base.sha256' "$NIGHTLY_PDK_MANIFEST")  $workdir/base.tar.gz" | sha256sum -c -
  nightly_pdk_extract "$workdir/base.tar.gz" "$workdir/base-x"
  [ -d "$workdir/base-x/$top_expected" ] ||
    nightly_die "base archive top directory is not ${top_expected} (GitHub archive layout changed?)"
  stage="$workdir/icsprout55-pdk-${version}"
  mv "$workdir/base-x/$top_expected" "$stage"

  assets_manifest="$stage/release-assets.sha256"
  if [[ -e "$stage/sha256/release-assets.sha256" ]]; then
    [[ ! -e $assets_manifest ]] || nightly_die "ambiguous PDK manifests"
    assets_manifest="$stage/sha256/release-assets.sha256"
  fi
  [[ -f $assets_manifest ]] || nightly_die "missing PDK release-assets.sha256"

  # Packages: extract each release asset as-is into its dest path (the
  # installer's extract_archive semantics).
  while read -r pkg; do
    [ -n "$pkg" ] || continue
    id="$(printf '%s' "$pkg" | jq -r '.name')"
    url="$(jq -er '.url' <<<"$pkg")"
    dest="$(printf '%s' "$pkg" | jq -r '.dest')"
    [ -n "$dest" ] || nightly_die "pdk package ${id} has no dest"
    nightly_log "pdk package ${id} -> ${dest}"
    mkdir -p "$stage/$dest"
    curl -fsSL --retry 3 --retry-delay 5 "$url" -o "$workdir/pkg.tar.bz2" || nightly_die "download failed: ${url}"
    digest="$(jq -er '.sha256' <<<"$pkg")"
    echo "$digest  $workdir/pkg.tar.bz2" | sha256sum -c -
    awk -v name="$id" -v hash="$digest" '$2 == name && $1 == hash {found=1} END {exit !found}' "$assets_manifest" ||
      nightly_die "digest for $id differs from PDK main"
    nightly_pdk_extract "$workdir/pkg.tar.bz2" "$stage/$dest"
  done <<<"$(jq -c '.packages[]' "$NIGHTLY_PDK_MANIFEST")"

  [[ "$(cat "$stage/VERSION")" == "ics55-v2" ]] || nightly_die "unsupported PDK main VERSION"
  # Validate the assembled tree against the installer's file list.
  while read -r rel; do
    [ -n "$rel" ] || continue
    [ -s "$stage/$rel" ] || nightly_die "assembled PDK is missing ${rel}"
  done <<<"$(jq -r '.verifyPaths[]' "$NIGHTLY_PDK_MANIFEST")"

  tarball="icsprout55-pdk-${version}.tar.gz"
  tar -czf "$workdir/$tarball" -C "$workdir" "icsprout55-pdk-${version}"
  cp "$workdir/$tarball" "$NIGHTLY_ASSETS_DIR/"
  nightly_sha256_sidecar "$NIGHTLY_ASSETS_DIR/$tarball"
  nightly_record_built "$tool" "$commit" "$version"
  nightly_log "pdk: assembled ${tarball} ($(du -h "$NIGHTLY_ASSETS_DIR/$tarball" | cut -f1))"
)
