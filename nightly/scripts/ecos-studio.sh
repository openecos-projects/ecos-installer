# ecos-studio nightly recipe: the Linux AppImage from the repository's own
# Makefile flow (install-apt-deps + setup + build) on an Ubuntu 22.04 runner.
# The AppImage does not embed ECC by design (it is fetched from the registry
# on first run), so a studio nightly rebuilds when studio itself moves.
# Builds land in $NIGHTLY_ASSETS_DIR; publishing happens in
# nightly_recipe_release.

nightly_studio_download_ecosup() {
  local dir="$1" asset="$2" repo="$NIGHTLY_RELEASE_REPO"
  local branch run_id
  if nightly_gh release download ecosup-bootstrap --repo "$repo" \
    --pattern "$asset" --pattern "$asset.sha256" --dir "$dir" &&
    [[ -f "$dir/$asset" && -f "$dir/$asset.sha256" ]]; then
    return
  fi

  # A failed or partial release download must never supply half of a pair.
  rm -f -- "$dir/$asset" "$dir/$asset.sha256"
  branch="$(nightly_gh api "repos/$repo" --jq '.default_branch')"
  [[ -n $branch ]] || nightly_die "missing default branch for $repo"
  run_id="$(nightly_gh api "repos/$repo/actions/workflows/publish-ecosup.yml/runs?branch=$branch&status=success&per_page=20" |
    jq -r --arg branch "$branch" '
      first(.workflow_runs[] | select(
        .conclusion == "success" and .head_branch == $branch and
        (.event == "push" or .event == "workflow_dispatch")
      ) | .id) // empty')"
  [[ $run_id =~ ^[0-9]+$ ]] || nightly_die "no trusted ecosup artifact in $repo"
  nightly_gh run download "$run_id" --repo "$repo" --name "$asset" --dir "$dir"
}

# Resolve paths in the caller's checkout, before entering the Studio clone.
nightly_studio_stage_ecosup() {
  local dir="$1/ecosup" asset=ecosup-linux-x86_64
  local bootstrap="${NIGHTLY_SITE_DIR:-$PWD/site}/v1/bootstrap"
  local ecosup_bin="${ECOSUP_BIN:-}" checksum expected actual
  if [[ -n $ecosup_bin ]]; then
    [[ $ecosup_bin == /* ]] || ecosup_bin="$PWD/$ecosup_bin"
  else
    mkdir "$dir"
    ecosup_bin="$dir/$asset"
    if [[ -f "$bootstrap/$asset" && -f "$bootstrap/$asset.sha256" ]]; then
      cp -- "$bootstrap/$asset" "$bootstrap/$asset.sha256" "$dir/"
    else
      nightly_studio_download_ecosup "$dir" "$asset"
    fi

    [[ -f $ecosup_bin && -f $ecosup_bin.sha256 && ! -L $ecosup_bin && ! -L $ecosup_bin.sha256 ]] ||
      nightly_die "missing or invalid ecosup bootstrap pair"
    # Read the whole sidecar, rejecting embedded NULs, extra records and
    # paths. Only hash the fixed staging path, never a name from the file.
    if IFS= read -r -d '' checksum <"$ecosup_bin.sha256"; then
      nightly_die "invalid ecosup checksum"
    fi
    [[ ${checksum%$'\n'} =~ ^([[:xdigit:]]{64})[[:blank:]]+[*]?"$asset"$ ]] ||
      nightly_die "invalid ecosup checksum"
    expected="${BASH_REMATCH[1],,}"
    actual="$(sha256sum <"$ecosup_bin")"
    [[ ${actual%% *} == "$expected" ]] || nightly_die "ecosup SHA-256 mismatch"
    chmod 755 "$ecosup_bin"
  fi

  if [[ ! -f $ecosup_bin || ! -x $ecosup_bin ]] || ! "$ecosup_bin" --version >/dev/null; then
    nightly_die "missing or unusable ecosup: $ecosup_bin"
  fi
  export ECOSUP_BIN="$ecosup_bin"
}

# Reuse this run's CPU archive or retrieve the exact previous signed object.
nightly_studio_stage_placeopt() {
  local root="$1/ecc-placeopt" archive previous name digest url
  local -a archives
  shopt -s nullglob
  archives=("$NIGHTLY_ASSETS_DIR"/ecc-placeopt-*-linux-x86_64-cpu.tar.gz)
  if [[ ${#archives[@]} == 0 ]]; then
    previous="${NIGHTLY_PREVIOUS:?}"
    name="$(jq -er '.components["ecc-placeopt"].archive_name' "$previous")"
    digest="$(jq -er '.components["ecc-placeopt"].archive_sha256' "$previous")"
    url="$(jq -er '.components["ecc-placeopt"].mirrors[] | select(.mirror_id=="cn-oss").url' "$previous")"
    [[ $name == ecc-placeopt-*-linux-x86_64-cpu.tar.gz && $name != */* ]] || nightly_die "invalid PlaceOpt name"
    archive="$1/$name"
    curl -fsSL --retry 3 "$url" -o "$archive"
    printf '%s  %s\n' "$digest" "$archive" | sha256sum -c -
  else
    [[ ${#archives[@]} == 1 ]] || nightly_die "expected one PlaceOpt archive"
    archive="${archives[0]}"
  fi
  nightly_unpack_placeopt "$archive" "$root"
  export CHIPCOMPILER_ECC_PLACEOPT_ROOT="$root"
  export ECC_PLACEOPT_BINARY="$root/bin/ecc-placeopt"
}

nightly_recipe_ecos_studio() (
  tool=ecos-studio
  repo="$(nightly_tool_repo ecos-studio)"
  head="$(nightly_resolve_head "$repo")"
  if ! nightly_tool_should_build "$tool" "$head"; then
    exit 0
  fi
  version="$(nightly_tool_version "$repo" "$head")"
  nightly_log "building ecos-studio ${version} from ${head}"

  : "${NIGHTLY_ASSETS_DIR:?}"
  workdir="$(mktemp -d)"
  # Cleanup is best-effort: a leftover workdir must not fail a green run.
  trap 'rm -rf "$workdir" 2>/dev/null || nightly_log "warning: could not clean $workdir"' EXIT

  nightly_studio_stage_ecosup "$workdir"
  nightly_clone "$repo" "$workdir/src"
  cd "$workdir/src" || exit 1

  # uv, pnpm, and Node come from the nix wrapper (pinned in
  # nix/modules/nightly.nix), so `make setup` skips its install-deps step and
  # dependency installation stays split between install-apt-deps (system) and
  # the wrapper (toolchains). Rust is pinned by the workflow
  # (dtolnay/rust-toolchain); the runner's preinstalled toolchain is not
  # trusted because its version drifts.
  sudo make install-apt-deps

  # Stamp the nightly version so the AppImage filename and About dialog
  # self-identify; the upstream tag-release consistency check does not run
  # here.
  jq --arg v "$version" '.version = $v' \
    ecos/gui/apps/desktop-electron/package.json >package.json.tmp
  mv package.json.tmp ecos/gui/apps/desktop-electron/package.json

  # Pre-init the submodules shallowly (the PDK submodule carries large binary
  # assets); make setup's plain `git submodule update` then finds every pin
  # already satisfied and adds nothing.
  git submodule update --init --recursive --depth 1
  make setup

  nightly_studio_stage_placeopt "$workdir"

  (cd ecos/gui && pnpm install --frozen-lockfile)
  make build

  mapfile -t appimages < <(find -L build -type f -name '*.AppImage' | sort)
  [ "${#appimages[@]}" -ge 1 ] || nightly_die "no AppImage produced under build/"

  # FUSE-free integrity smoke: extraction must succeed on any host.
  first_appimage="$(readlink -f "${appimages[0]}")"
  chmod +x "$first_appimage"
  (cd "$workdir" && "$first_appimage" --appimage-extract >/dev/null)

  for appimage in "${appimages[@]}"; do
    name="$(basename "$appimage")"
    cp "$appimage" "$NIGHTLY_ASSETS_DIR/$name"
    nightly_sha256_sidecar "$NIGHTLY_ASSETS_DIR/$name"
  done
  nightly_record_built "$tool" "$head" "$version"
  nightly_log "$tool: staged"
)
