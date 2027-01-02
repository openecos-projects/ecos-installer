# Aggregate the upstream portable CPU build. Keep its versioned archive root
# intact so snapshot.py can record the actual strip prefix.
nightly_unpack_placeopt() {
  local archive="$1" root="$2"
  mkdir -p "$root"
  tar -xzf "$archive" --strip-components 1 -C "$root"
  [[ -x "$root/bin/ecc-placeopt" && -s "$root/share/ecc-placeopt/build-manifest.json" && -s "$root/share/ecc-placeopt/licenses/LICENSE.opensta" ]] ||
    nightly_die "incomplete ecc-placeopt runtime"
  jq -e '.opensta_linked == true and .profile == "cpu-opensta" and ((.timing_backend_capabilities // []) | index("opensta") != null)' \
    "$root/share/ecc-placeopt/build-manifest.json" >/dev/null ||
    nightly_die "ecc-placeopt build-manifest.json does not report cpu-opensta with opensta linked"
  env -u LD_LIBRARY_PATH -u LD_PRELOAD timeout 10 "$root/bin/ecc-placeopt" --version
  env -u LD_LIBRARY_PATH -u LD_PRELOAD timeout 10 "$root/bin/ecc-placeopt" --help >/dev/null
}

nightly_recipe_ecc_placeopt() (
  tool=ecc-placeopt
  repo="$(nightly_tool_repo "$tool")"
  : "${NIGHTLY_ASSETS_DIR:?}" "${NIGHTLY_DEPS_TOKEN:?NIGHTLY_READ_TOKEN needs Actions:read on ecc-placeopt}"
  run="$(nightly_latest_green_run "$repo" ci.yml)"
  if [[ -z $run ]]; then
    nightly_log "$tool: no green CI run on main yet; skipping"
    exit 0
  fi
  run_id="${run%% *}"
  head="${run#* }"
  if ! nightly_tool_should_build "$tool" "$head"; then
    exit 0
  fi

  workdir="$(mktemp -d)"
  trap 'rm -rf "$workdir"' EXIT
  nightly_log "aggregating $tool from $repo CI run $run_id ($head)"
  nightly_gh_deps run download "$run_id" --repo "$repo" \
    --name ecc-placeopt-linux-x86_64-cpu --dir "$workdir/artifact"
  shopt -s nullglob
  tarballs=("$workdir/artifact"/ecc-placeopt-v*-linux-x86_64-cpu.tar.gz)
  [[ ${#tarballs[@]} == 1 ]] || nightly_die "expected one ecc-placeopt CPU archive"
  archive="${tarballs[0]}"
  read -r digest _ <"$archive.sha256"
  [[ $digest =~ ^[a-f0-9]{64}$ ]] || nightly_die "invalid ecc-placeopt checksum"
  printf '%s  %s\n' "$digest" "$archive" | sha256sum -c -
  nightly_unpack_placeopt "$archive" "$workdir/smoke"

  version="$(nightly_tool_version "$repo" "$head")"
  asset="$NIGHTLY_ASSETS_DIR/ecc-placeopt-v${version}-linux-x86_64-cpu.tar.gz"
  cp "$archive" "$asset"
  nightly_sha256_sidecar "$asset"
  nightly_record_built "$tool" "$head" "$version"
  nightly_log "$tool: staged"
)
