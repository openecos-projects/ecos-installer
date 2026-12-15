# Prepare a component plan. Publishing credentials are only available in
# the separate protected job, never to upstream build recipes.
nightly_recipe_release() (
  : "${NIGHTLY_ASSETS_DIR:?}" "${NIGHTLY_PREVIOUS:?}"
  workdir="$(mktemp -d)"
  trap 'rm -rf "$workdir"' EXIT
  declare -A tool_version=() tool_commit=()
  tag="$(nightly_repo_tag)"
  plan="$NIGHTLY_ASSETS_DIR/release.json"
  jq -n --arg tag "$tag" --arg tree "$(nightly_recipe_tree)" \
    '{tag:$tag, recipe_tree:$tree, tools:{}}' >"$plan"
  for tool in $NIGHTLY_TOOLS; do
    fresh=false
    if [[ -f "$NIGHTLY_ASSETS_DIR/$tool.commit" ]]; then
      commit="$(cat "$NIGHTLY_ASSETS_DIR/$tool.commit")"
      version="$(cat "$NIGHTLY_ASSETS_DIR/$tool.version")"
      fresh=true
    else
      commit="$(jq -er --arg t "$tool" '.provenance.tools[$t].commit' "$NIGHTLY_PREVIOUS")"
      version="$(jq -er --arg t "$tool" '.provenance.tools[$t].version' "$NIGHTLY_PREVIOUS")"
      head="$(nightly_effective_head "$tool" "$(nightly_tool_repo "$tool")")"
      [[ -z "$head" || "$head" == "$commit" ]] || nightly_die "$tool moved without rebuilding"
      [[ ${NIGHTLY_BUNDLE:-0} != 1 ]] || nightly_die "legacy bundles require all tools"
    fi
    tool_version[$tool]="$version"
    tool_commit[$tool]="$commit"
    jq --arg t "$tool" --arg v "$version" --arg c "$commit" --argjson fresh "$fresh" \
      '.tools[$t]={version:$v,commit:$c,fresh:$fresh}' "$plan" >"$plan.tmp"
    mv "$plan.tmp" "$plan"
  done
  oss_lock="$("$ECC_OSS_LOCK" resolve "$(nightly_tool_repo ecc)" "${tool_commit[ecc]}")"
  read -r oss_date oss_sha <<<"$oss_lock"
  jq --arg date "$oss_date" --arg sha "$oss_sha" '.oss={date:$date,sha256:$sha}' "$plan" >"$plan.tmp"
  mv "$plan.tmp" "$plan"
  if [[ ${NIGHTLY_BUNDLE:-0} != 1 ]]; then exit 0; fi

  bundle_name="ecos-nightly-linux-x86_64"
  bundle_root="$workdir/$bundle_name"
  nightly_assemble_bundle "$NIGHTLY_ASSETS_DIR" "$bundle_root"

  nightly_log "release: assembling bundle and notes for ${tag}"
  # The manifest the installer validates against; written after the tag is
  # known, before the bundle is tarred.
  nightly_write_bundle_manifest "$bundle_root" "$tag"
  printf '\n[oss_cad_suite]\nversion = "%s"\nsha256 = "%s"\n' "$oss_date" "$oss_sha" >>"$bundle_root/ecos-manifest.toml"
  cat >"$bundle_root/README.md" <<EOF
# ECOS nightly toolchain bundle (Linux x86_64)

Release: ${tag}

| tool | version | source commit |
|---|---|---|
| ecc | ${tool_version[ecc]} | ${tool_commit[ecc]} |
| ecc-sizer | ${tool_version["ecc-sizer"]} | ${tool_commit["ecc-sizer"]} |
| kepler-formal | ${tool_version["kepler-formal"]} | ${tool_commit["kepler-formal"]} |
| pdk (ics55) | ${tool_version["pdk"]} | ${tool_commit["pdk"]} |
| ecos-studio | ${tool_version["ecos-studio"]} | ${tool_commit["ecos-studio"]} |

The installer can add OSS CAD Suite ${oss_date}, locked by this ECC build
(\`curl -fsSL https://release.openecos.com/installers/ecc/latest/ecc-installer.sh | sh -s -- --nightly-tag ${tag} --with-toolchain\`).

Layout: \`ecc/\` — ECC CLI (PyInstaller onedir, run \`ecc/ecc\`),
\`ecc-sizer/\` — portable Sizer runtime (run \`ecc-sizer/bin/Sizer\`),
\`kepler-formal/\` — Kepler formal verification (run \`kepler-formal/kepler-formal\`),
\`pdk/\` — the assembled ICS55 PDK (point ECC_PDK_ROOT here),
\`studio/\` — the ECOS Studio AppImage (run it after extraction).

Experimental Nightly. Alpha is also a test channel.
EOF
  tar -czf "$workdir/${bundle_name}.tar.gz" -C "$workdir" "$bundle_name"
  cp "$workdir/${bundle_name}.tar.gz" "$NIGHTLY_ASSETS_DIR/"
  nightly_sha256_sidecar "$NIGHTLY_ASSETS_DIR/${bundle_name}.tar.gz"

  # The CLI bundle drops studio/: the installer (--nightly) never installs
  # the AppImage, so it should not have to download it either.
  cli_name="${NIGHTLY_CLI_BUNDLE_NAME:?injected from toolchain.toml by the nix wrapper}"
  nightly_pack_cli_bundle "$bundle_root" "$workdir/$cli_name" "$tag"
  tar -czf "$workdir/${cli_name}.tar.gz" -C "$workdir" "$cli_name"
  cp "$workdir/${cli_name}.tar.gz" "$NIGHTLY_ASSETS_DIR/"
  nightly_sha256_sidecar "$NIGHTLY_ASSETS_DIR/${cli_name}.tar.gz"
)
