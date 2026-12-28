# Shared helpers for the nightly build recipes (nix run .#nightly-build).
#
# nix/modules/nightly.nix concatenates this library, every
# nightly/scripts/<tool>.sh (each defining one nightly_recipe_<tool>
# function), nightly/scripts/release.sh (the publish stage), and
# nightly/dispatch.sh into the nightly-build app. Nothing here is executed
# standalone.
#
# Stage changed components for the signed snapshot publisher. Only the
# optional compatibility build also assembles two legacy tarballs.
#
# Required environment:
#   GH_TOKEN              contents:read for staging, write for legacy latest
#   NIGHTLY_ASSETS_DIR    absolute path of the run's asset staging directory;
#                         recipes drop <asset>, <asset>.sha256,
#                         <tool>.commit and <tool>.version there
# Optional environment:
#   NIGHTLY_READ_TOKEN    read-only token for ECC and PlaceOpt CI artifacts
#   NIGHTLY_RELEASE_REPO  publish target (default openecos-projects/ecos-installer)
#   NIGHTLY_RECIPE_TREE   `git rev-parse HEAD:nightly` of the ecos-installer
#                         checkout driving the build; recorded in the release
#                         body so a recipe change forces a rebuild even when
#                         no source commit moved. Defaults to the caller's
#                         working tree, else "unknown" (never skips).
#   NIGHTLY_DATE          YYYYMMDD override for the tag's date stamp
#   NIGHTLY_FORCE=1       build even when the latest nightly already covers a
#                         tool's HEAD with an unchanged recipe
#   NIGHTLY_SUFFIX=N      integer >= 2 overriding the same-day rerun suffix
#                         (default: auto-increment past any colliding tag)
#   NIGHTLY_PREVIOUS      verified prior Snapshot payload or {} on bootstrap

# Repo-level release tags are strict SemVer 2.0: v<base>-nightly.<yyyymmdd>[.N]
# where <base> comes from this repository's own tags (0.1.0 until the first
# stable tag exists here). Per-tool versions keep the richer
# <toolbase>-nightly.<yyyymmdd>.g<sha> form and live in asset names and the
# release body (a single release tag cannot carry three shas).
#
# NIGHTLY_TAG_BODY_RE is single-sourced in toolchain.toml ([nightly] tag_re)
# and injected by the nix wrapper (and the syntax check); the installer gets
# the same value as its NIGHTLY_TAG_RE placeholder.
: "${NIGHTLY_TAG_BODY_RE:?injected from toolchain.toml by the nix wrapper}"
NIGHTLY_TAG_RE="^${NIGHTLY_TAG_BODY_RE}\$"
# Strict SemVer 2.0.0 (no leading zeros) for the tags eligible as a tool's
# nightly base; keeps the numeric comparisons below free of leading-zero
# ambiguity.
NIGHTLY_BASE_TAG_RE='^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-((0|[1-9][0-9]*|[0-9]*[a-zA-Z-][0-9a-zA-Z-]*)(\.(0|[1-9][0-9]*|[0-9]*[a-zA-Z-][0-9a-zA-Z-]*))*))?$'

# Consumed by the recipes and the publish stage (concatenated into the same
# app; shellcheck sees this file in isolation).
# shellcheck disable=SC2034
NIGHTLY_TOOLS="ecc ecc-placeopt kepler-formal ecos-studio pdk"
NIGHTLY_RELEASE_REPO="${NIGHTLY_RELEASE_REPO:-openecos-projects/ecos-installer}"

nightly_log() {
  echo "nightly: $*" >&2
}

nightly_die() {
  echo "nightly: error: $*" >&2
  exit 1
}

# gh with the release token (this repository). dispatch.sh moves GH_TOKEN to
# NIGHTLY_GH_TOKEN and unsets it, so third-party build code (containers, make,
# pnpm) never inherits a token; only these explicit calls get one.
nightly_gh() {
  GH_TOKEN="$NIGHTLY_GH_TOKEN" gh "$@"
}

# gh for cross-repo dependency reads (ECC and PlaceOpt CI artifacts,
# the kepler-formal nightly release listing). Uses the read-only
# NIGHTLY_READ_TOKEN when present so the release token's scope stays minimal;
# falls back to the release token (works for public-repo release reads, but
# not for cross-repo Actions).
nightly_gh_deps() {
  local token="${NIGHTLY_DEPS_TOKEN:-$NIGHTLY_GH_TOKEN}"
  GH_TOKEN="$token" gh "$@"
}

nightly_tool_repo() {
  case "$1" in
  ecc) printf 'openecos-projects/ecc\n' ;;
  ecc-placeopt) printf 'openecos-projects/ecc-placeopt\n' ;;
  ecc-sizer) printf 'openecos-projects/ecc-sizer\n' ;;
  kepler-formal) printf 'openecos-projects/kepler-formal\n' ;;
  ecos-studio) printf 'openecos-projects/ecos-studio\n' ;;
  pdk) printf 'openecos-projects/icsprout55-pdk\n' ;;
  *) nightly_die "unknown tool: $1" ;;
  esac
}

# Print the default-branch HEAD sha of a GitHub repository (unauthenticated).
nightly_resolve_head() {
  local repo="$1"
  local sha
  if ! sha="$(git ls-remote "https://github.com/${repo}.git" HEAD)"; then
    nightly_die "git ls-remote HEAD failed for ${repo}"
  fi
  sha="${sha%%[!0-9a-f]*}"
  [[ $sha =~ ^[0-9a-f]{40}$ ]] || nightly_die "unexpected HEAD for ${repo}: ${sha}"
  printf '%s\n' "$sha"
}

# Print "<run_id> <head_sha>" of the newest successful run of <workflow> on
# <repo>'s main (optionally filtered to one event type). Empty when none
# exists. Success is filtered server-side (status=success), so a streak of
# failures can never push the last green run out of the page window.
# Needs the deps token (Actions:read).
nightly_latest_green_run() {
  local repo="$1" workflow="$2" event="${3:-}"
  local url="repos/${repo}/actions/workflows/${workflow}/runs?branch=main&status=success&per_page=5"
  if [ -n "$event" ]; then
    url="${url}&event=${event}"
  fi
  # Build the per-run string list first: first|join over an empty set would
  # otherwise print " " (a single space), which is not an empty result.
  nightly_gh_deps api "$url" \
    --jq '[.workflow_runs[] | [.id, .head_sha] | join(" ")][0] // empty'
}

# Print the newest commit on <repo>'s main with a successful scheduled run
# of <workflow> — the "nightly check" gate. A manually dispatched green run
# is the bootstrap/fallback. Empty when no green run exists yet. The event
# filter is server-side (per_page is ample for a daily schedule), so no
# pagination is needed. Needs the deps token (Actions:read).
nightly_checked_head() {
  local repo="$1" workflow="$2"
  local out
  out="$(nightly_latest_green_run "$repo" "$workflow" schedule)"
  if [ -z "$out" ]; then
    out="$(nightly_latest_green_run "$repo" "$workflow" workflow_dispatch)"
  fi
  printf '%s\n' "${out#* }"
}

# Print "<tag> <target_commitish>" of the newest kepler-formal nightly
# prerelease upstream (their pipeline skips days without changes, so this
# deliberately lags the default-branch HEAD).
nightly_kepler_upstream() {
  local repo tag commit
  repo="$(nightly_tool_repo kepler-formal)"
  tag="$(nightly_gh_deps api "repos/${repo}/releases?per_page=20" \
    --jq '.[] | select(.prerelease == true and .draft == false) | .tag_name' |
    { grep -E '^v[0-9]+\.[0-9]+\.[0-9]+-nightly\.[0-9]{8}(\.[1-9][0-9]*)?$' || true; } |
    nightly_sort_tags_desc |
    sed -n '1p')"
  [ -n "$tag" ] || nightly_die "no nightly prerelease found on ${repo}"
  commit="$(nightly_gh_deps api "repos/${repo}/releases/tags/${tag}" --jq '.target_commitish')" ||
    nightly_die "could not read release ${tag} on ${repo}"
  printf '%s %s\n' "$tag" "$commit"
}

# Print the commit a tag points at (peeled for annotated tags; an exact
# ref-pattern query alone returns only the tag object line).
nightly_tag_commit() {
  local repo="$1" tag="$2"
  local out plain peeled
  out="$(git ls-remote --tags "https://github.com/${repo}.git" "refs/tags/${tag}" "refs/tags/${tag}^{}")" ||
    nightly_die "could not resolve tag ${tag} on ${repo}"
  peeled="$(printf '%s\n' "$out" | sed -n "s#\\([0-9a-f]\\{40\\}\\)[[:space:]]refs/tags/${tag//./\\.}\\^{}\$#\\1#p")"
  plain="$(printf '%s\n' "$out" | sed -n "s#\\([0-9a-f]\\{40\\}\\)[[:space:]]refs/tags/${tag//./\\.}\$#\\1#p")"
  if [ -n "$peeled" ]; then
    printf '%s\n' "${peeled%%$'\n'*}"
  else
    [ -n "$plain" ] || nightly_die "tag ${tag} not found on ${repo}"
    printf '%s\n' "${plain%%$'\n'*}"
  fi
}

# The commit a tool's nightly is allowed to build. ecc is gated on its
# repository's nightly CI check (ci.yml on a schedule); kepler-formal follows
# its own repository's latest nightly build; the PDK follows the installer lock for upstream main; everything else tracks the default-branch HEAD.
nightly_effective_head() {
  local tool="$1" repo="$2"
  case "$tool" in
  ecc)
    nightly_checked_head "$repo" ci.yml
    ;;
  ecc-placeopt | ecc-sizer)
    # Aggregation follows the newest green CI run on main, not bare HEAD.
    local run
    run="$(nightly_latest_green_run "$repo" ci.yml)"
    printf '%s\n' "${run#* }"
    ;;
  kepler-formal)
    local up
    up="$(nightly_kepler_upstream)"
    printf '%s\n' "${up#* }"
    ;;
  pdk)
    jq -er '.version' "$NIGHTLY_PDK_MANIFEST"
    ;;
  *)
    nightly_resolve_head "$repo"
    ;;
  esac
}

# Compare two numeric SemVer identifiers without arithmetic (no overflow on
# huge-but-legal identifiers): strict SemVer forbids leading zeros, so a
# longer digit string is the larger number, and equal-length strings compare
# lexically.
nightly_numeric_compare() {
  local x="$1" y="$2"
  if ((${#x} != ${#y})); then
    ((${#x} < ${#y})) && printf -- '-1\n' || printf '1\n'
  elif [[ $x != "$y" ]]; then
    [[ $x < $y ]] && printf -- '-1\n' || printf '1\n'
  else
    printf '0\n'
  fi
}

# Increment a decimal string of any size (single-digit carry only, so no bash
# arithmetic can overflow).
nightly_increment_decimal() {
  local digits="$1" carry=1 out="" i d
  for ((i = ${#digits} - 1; i >= 0; i--)); do
    d="${digits:i:1}"
    if ((carry)); then
      if [ "$d" = 9 ]; then
        d=0
      else
        d=$((d + 1))
        carry=0
      fi
    fi
    out="${d}${out}"
  done
  ((carry)) && out="1${out}"
  printf '%s\n' "$out"
}

# Compare two SemVer versions (no leading v) per SemVer 2.0.0 precedence;
# prints -1, 0, or 1. The tag lists here are small, so a correct bash
# comparison beats a clever sort (sort -V is not SemVer-aware: it orders a
# stable tag before its own prereleases).
nightly_semver_compare() {
  local a="$1" b="$2"
  local a_core="${a%%-*}" b_core="${b%%-*}"
  local a_pre="" b_pre=""
  [[ $a == *-* ]] && a_pre="${a#*-}"
  [[ $b == *-* ]] && b_pre="${b#*-}"
  local i x y
  local ac bc
  IFS=. read -ra ac <<<"$a_core"
  IFS=. read -ra bc <<<"$b_core"
  for i in 0 1 2; do
    x="${ac[i]:-0}"
    y="${bc[i]:-0}"
    if [ "$x" != "$y" ]; then
      nightly_numeric_compare "$x" "$y"
      return
    fi
  done
  # No prerelease outranks any prerelease at the same core.
  if [ -z "$a_pre" ] || [ -z "$b_pre" ]; then
    if [ -z "$a_pre" ] && [ -z "$b_pre" ]; then
      printf '0\n'
    elif [ -z "$a_pre" ]; then
      printf '1\n'
    else
      printf -- '-1\n'
    fi
    return
  fi
  local ap bp
  IFS=. read -ra ap <<<"$a_pre"
  IFS=. read -ra bp <<<"$b_pre"
  local n
  n=$((${#ap[@]} > ${#bp[@]} ? ${#ap[@]} : ${#bp[@]}))
  for ((i = 0; i < n; i++)); do
    # A longer prerelease list wins once all shared identifiers are equal.
    if [ $i -ge ${#ap[@]} ]; then
      printf -- '-1\n'
      return
    fi
    if [ $i -ge ${#bp[@]} ]; then
      printf '1\n'
      return
    fi
    x="${ap[i]}"
    y="${bp[i]}"
    if [[ $x =~ ^[0-9]+$ ]] && [[ $y =~ ^[0-9]+$ ]]; then
      if [[ $x != "$y" ]]; then
        nightly_numeric_compare "$x" "$y"
        return
      fi
    elif [[ $x =~ ^[0-9]+$ ]]; then
      # Numeric identifiers rank below alphanumeric ones.
      printf -- '-1\n'
      return
    elif [[ $y =~ ^[0-9]+$ ]]; then
      printf '1\n'
      return
    elif [[ $x != "$y" ]]; then
      [[ $x < $y ]] && printf -- '-1\n' || printf '1\n'
      return
    fi
  done
  printf '0\n'
}

# Print the base version (no leading v) that a tool's nightlies sort just
# below: the next planned release. Derived from the tool repository's highest
# non-nightly semver tag: a trailing numeric prerelease identifier is
# incremented (0.1.0-alpha.12 -> 0.1.0-alpha.13), a non-numeric one gains one
# (0.1.0-alpha -> 0.1.0-alpha.1), and a stable tag bumps the patch component
# (0.5.0 -> 0.5.1).
nightly_base_version() {
  local repo="$1"
  local tags tag base core pre last bumped
  local raw
  if ! raw="$(git ls-remote --tags "https://github.com/${repo}.git")"; then
    nightly_die "could not list tags for ${repo}"
  fi
  # Filtering is local and may legitimately yield nothing (a repository with
  # no tags yet); keep it out of the network guard. The trailing || true
  # keeps a no-match grep from failing the pipeline under pipefail.
  tags="$(
    printf '%s\n' "$raw" |
      sed 's#.*refs/tags/##' |
      grep -v '\^{}$' |
      grep -E "$NIGHTLY_BASE_TAG_RE" |
      grep -v -- '-nightly' || true
  )"
  if [[ -z $tags && $repo == openecos-projects/ecc-placeopt ]]; then
    # CI artifacts can precede the first tagged CPU release.
    echo 0.1.0
    return
  fi
  [ -n "$tags" ] || nightly_die "no non-nightly semver tag found on ${repo}"
  tag=""
  local candidate
  while read -r candidate; do
    [ -n "$candidate" ] || continue
    if [ -z "$tag" ] || [ "$(nightly_semver_compare "${candidate#v}" "${tag#v}")" = "1" ]; then
      tag="$candidate"
    fi
  done <<<"$tags"
  base="${tag#v}"
  case "$base" in
  *-*)
    core="${base%%-*}"
    pre="${base#*-}"
    last="${pre##*.}"
    if [[ $last =~ ^[0-9]+$ ]]; then
      if [[ $pre == *.* ]]; then
        bumped="${pre%.*}.$(nightly_increment_decimal "$last")"
      else
        # Single-identifier prerelease (v1.2.3-1 -> 1.2.3-2, not 1.2.3-1.2).
        bumped="$(nightly_increment_decimal "$last")"
      fi
    else
      bumped="${pre}.1"
    fi
    printf '%s-%s\n' "$core" "$bumped"
    ;;
  *)
    core="$base"
    printf '%s.%s\n' "${core%.*}" "$(nightly_increment_decimal "${core##*.}")"
    ;;
  esac
}

# Print a tool's nightly version: <toolbase>-nightly.<yyyymmdd>.g<shortsha>.
nightly_tool_version() {
  local repo="$1" sha="$2"
  local base date short
  base="$(nightly_base_version "$repo")"
  date="${NIGHTLY_DATE:-$(date -u +%Y%m%d)}"
  [[ $date =~ ^[0-9]{8}$ ]] || nightly_die "NIGHTLY_DATE must be YYYYMMDD, got '${date}'"
  short="${sha:0:7}"
  printf '%s-nightly.%s.g%s\n' "$base" "$date" "$short"
}

# The recipe tree hash feeding the skip check.
nightly_recipe_tree() {
  if [ -n "${NIGHTLY_RECIPE_TREE:-}" ]; then
    printf '%s\n' "$NIGHTLY_RECIPE_TREE"
  else
    git rev-parse HEAD:nightly 2>/dev/null || echo unknown
  fi
}

# Sort nightly tags newest-first (stdin, one per line) by the tag's own
# SemVer semantics: the releases API returns creation order, which a backfill
# with NIGHTLY_DATE would falsify. Used only for legacy downloads.
nightly_sort_tags_desc() {
  local -a tags=()
  mapfile -t tags
  local i j best tmp
  for ((i = 0; i < ${#tags[@]}; i++)); do
    best=$i
    for ((j = i + 1; j < ${#tags[@]}; j++)); do
      if [ "$(nightly_semver_compare "${tags[j]#v}" "${tags[best]#v}")" = "1" ]; then
        best=$j
      fi
    done
    if [ "$best" != "$i" ]; then
      tmp="${tags[i]}"
      tags[i]="${tags[best]}"
      tags[best]="$tmp"
    fi
  done
  if [ ${#tags[@]} -gt 0 ]; then
    printf '%s\n' "${tags[@]}"
  fi
}

# The publisher verifies both envelopes and their digest link before the
# build. Never take component identity from editable release notes.
nightly_tool_should_build() {
  local tool="$1" head="$2" previous="${NIGHTLY_PREVIOUS:?}"
  if [[ ${NIGHTLY_FORCE:-0} == 1 || ${NIGHTLY_BUNDLE:-0} == 1 ]]; then
    return 0
  fi
  if jq -e --arg tool "$tool" --arg sha "$head" --arg tree "$(nightly_recipe_tree)" '
    .provenance.tools[$tool].commit == $sha and
    .provenance.recipe_tree == $tree and $tree != "unknown"
  ' "$previous" >/dev/null; then
    nightly_log "$tool: unchanged at $head"
    return 1
  fi
  return 0
}

# Clone <repo> (default branch, shallow) into <dest>; extra args are passed to
# git clone (e.g. --recurse-submodules --shallow-submodules).
nightly_clone() {
  local repo="$1" dest="$2"
  shift 2
  git clone --depth 1 "$@" "https://github.com/${repo}.git" "$dest"
}

# Write <file>.sha256 next to <file> (basename form, as consumers expect).
nightly_sha256_sidecar() {
  local file="$1"
  (cd "$(dirname "$file")" && sha256sum "$(basename "$file")" >"$(basename "$file").sha256")
}

# Substitute one @placeholder@ in the bundle manifest. Values land inside
# TOML strings, so reject anything that could break the quoting (or the sed
# replacement); the template's structure is fixed at eval time (see
# nix/modules/nightly.nix).
nightly_manifest_substitute() {
  local file="$1" placeholder="$2" value="$3"
  case "$value" in
  "" | *'"'* | *\\* | *'&'* | *'|'* | *$'\n'* | *$'\r'*)
    nightly_die "manifest value for ${placeholder} is empty or not TOML-safe"
    ;;
  esac
  sed -i "s|${placeholder}|${value}|g" "$file"
}

# Write ecos-manifest.toml into the bundle root from the eval-time template.
# Reads the caller-scoped tool_version/tool_commit associative arrays of
# nightly_recipe_release (keyed by $NIGHTLY_TOOLS names).
nightly_write_bundle_manifest() {
  local bundle_root="$1" tag="$2"
  local template="${NIGHTLY_BUNDLE_MANIFEST_TEMPLATE:?}"
  local out="${bundle_root}/ecos-manifest.toml"
  local tool uc
  cp "$template" "$out"
  nightly_manifest_substitute "$out" "@NIGHTLY_TAG@" "$tag"
  for tool in $NIGHTLY_TOOLS; do
    uc="$(printf '%s' "$tool" | tr 'a-z-' 'A-Z_')"
    nightly_manifest_substitute "$out" "@NIGHTLY_${uc}_VERSION@" "${tool_version[$tool]:?}"
    nightly_manifest_substitute "$out" "@NIGHTLY_${uc}_COMMIT@" "${tool_commit[$tool]:?}"
  done
  if grep -q '@NIGHTLY_[A-Z_]*@' "$out"; then
    nightly_die "bundle manifest still carries unsubstituted placeholders"
  fi
}

# Both bundle READMEs point to the signed snapshot for their exact tag.
nightly_install_notes() {
  local tag="$1"
  cat <<EOF
For a managed installation, use a trusted \`ecosup\` and the signed 9T
snapshot for this tag. Review the installation plan before proceeding.

    ecosup resolve --channel nightly --version ${tag} --with-toolchain --pdk-profile standard
    ecosup install --channel nightly --version ${tag} --with-toolchain --pdk-profile standard
    ecosup exec --profile cli -- ecc pdk verify --profile standard --json
EOF
}

# Create the CLI variant of the bundle next to the full one: hardlink-copy
# (same filesystem, no data duplication), drop the Studio AppImage, and
# replace the README. The ecos-manifest.toml is shared unchanged.
nightly_pack_cli_bundle() {
  local bundle_root="$1" cli_root="$2" tag="$3"
  cp -al "$bundle_root" "$cli_root" || nightly_die "could not hardlink-copy the bundle"
  rm -rf "$cli_root/studio"
  # The hardlinked files share inodes with the full bundle: rewrite the
  # README through a fresh inode instead of truncating in place.
  rm -f "$cli_root/README.md"
  cat >"$cli_root/README.md" <<EOF
# ECOS nightly toolchain bundle, CLI edition (Linux x86_64)

Release: ${tag}

The CLI bundle contains \`ecc/\`, \`ecc-placeopt/\`, \`kepler-formal/\` and \`pdk/\`.

$(nightly_install_notes "$tag")

Experimental Nightly. Alpha is also a test channel.
EOF
}

# Record a built tool's provenance for the publish stage and the next run's
# skip check.
nightly_record_built() {
  local tool="$1" head="$2" version="$3"
  : "${NIGHTLY_ASSETS_DIR:?}"
  printf '%s\n' "$head" >"${NIGHTLY_ASSETS_DIR}/${tool}.commit"
  printf '%s\n' "$version" >"${NIGHTLY_ASSETS_DIR}/${tool}.version"
}

# Compute the repository-level nightly tag: v<base>-nightly.<yyyymmdd>[.N].
# The base comes from this repository's own non-nightly tags and stays 0.1.0
# until a stable tag exists here. A colliding same-day tag (forced rerun,
# recipe change) moves to the next free .N suffix; NIGHTLY_SUFFIX overrides.
nightly_repo_tag() {
  local base date tag existing max_n
  # NOTE: a `|| true` after a command substitution cannot rescue a helper
  # that dies with `exit`: the exit terminates the substitution subshell
  # before the || handler ever runs. Catch the failure with if/! instead.
  if ! base="$(nightly_base_version "$NIGHTLY_RELEASE_REPO" 2>/dev/null)"; then
    # No tags on this repository yet (first nightly ever): the series starts
    # at 0.1.0 until a stable tag exists here.
    base="0.1.0"
    nightly_log "no tags on ${NIGHTLY_RELEASE_REPO} yet; using base 0.1.0"
  fi
  date="${NIGHTLY_DATE:-$(date -u +%Y%m%d)}"
  [[ $date =~ ^[0-9]{8}$ ]] || nightly_die "NIGHTLY_DATE must be YYYYMMDD, got '${date}'"
  tag="v${base%%-*}-nightly.${date}"
  if [ -n "${NIGHTLY_SUFFIX:-}" ]; then
    if ! [[ $NIGHTLY_SUFFIX =~ ^[1-9][0-9]*$ ]] || [ "$NIGHTLY_SUFFIX" -lt 2 ]; then
      nightly_die "NIGHTLY_SUFFIX must be an integer >= 2, got '${NIGHTLY_SUFFIX}'"
    fi
    tag="${tag}.${NIGHTLY_SUFFIX}"
  else
    if ! existing="$(git ls-remote --tags "https://github.com/${NIGHTLY_RELEASE_REPO}.git" "refs/tags/${tag}" "refs/tags/${tag}.[0-9]*" |
      sed 's#.*refs/tags/##')"; then
      nightly_die "could not query tags on ${NIGHTLY_RELEASE_REPO}"
    fi
    if printf '%s\n' "$existing" | grep -Fqx "$tag"; then
      max_n="$(printf '%s\n' "$existing" | sed -n "s/^${tag//./\\.}\.\([0-9][0-9]*\)\$/\1/p" | sort -n | tail -n 1)"
      # The plain tag counts as .1, so the next free suffix is max+1.
      tag="${tag}.$(nightly_increment_decimal "${max_n:-1}")"
      nightly_log "same-day tag collision; using ${tag}"
    fi
  fi
  [[ $tag =~ $NIGHTLY_TAG_RE ]] ||
    nightly_die "internal error: computed tag '${tag}' does not match the nightly scheme"
  printf '%s\n' "$tag"
}

# Run the smoke-test binary <path> with <args...> inside a clean ubuntu:24.04
# container (newer glibc than the build images, no development packages): the
# artifact can only start if it carries every non-system dependency itself.
nightly_clean_distro_smoke() {
  local root_on_host="$1" entrypoint="$2"
  shift 2
  command -v docker >/dev/null 2>&1 || nightly_die "clean-distro smoke test needs docker"
  docker run --rm -v "${root_on_host}:/pkg:ro" ubuntu:24.04 "/pkg/${entrypoint}" "$@"
}

# Assemble the combined bundle tree from the staged per-tool assets —
# oss-cad-suite style, one tarball for the whole toolchain: ecc/ holds the
# PyInstaller onedir contents, ecc-placeopt/ and kepler-formal/ the portable
# runtimes, pdk/ the assembled ICS55 PDK, and studio/ the AppImage.
nightly_assemble_bundle() {
  local assets="$1" bundle_root="$2"
  mkdir -p "$bundle_root/ecc" "$bundle_root/ecc-placeopt" "$bundle_root/kepler-formal" "$bundle_root/pdk" "$bundle_root/studio"
  tar -xzf "$assets/ecc-cli-linux-x86_64.tar.gz" -C "$bundle_root/ecc" ||
    nightly_die "bundle: could not unpack the ecc tarball"
  shopt -s nullglob
  local tarballs
  tarballs=("$assets"/ecc-placeopt-*-linux-x86_64-cpu.tar.gz)
  [ ${#tarballs[@]} -eq 1 ] || nightly_die "bundle: expected one ecc-placeopt tarball"
  tar -xzf "${tarballs[0]}" --strip-components 1 -C "$bundle_root/ecc-placeopt" ||
    nightly_die "bundle: could not unpack the ecc-placeopt tarball"
  tarballs=("$assets"/kepler-formal-*-linux-x86_64.tar.gz)
  [ ${#tarballs[@]} -ge 1 ] || nightly_die "bundle: no kepler-formal tarball available"
  tar -xzf "${tarballs[0]}" --strip-components 1 -C "$bundle_root/kepler-formal" ||
    nightly_die "bundle: could not unpack the kepler-formal tarball"
  tarballs=("$assets"/icsprout55-pdk-*.tar.gz)
  [ ${#tarballs[@]} -eq 1 ] || nightly_die "bundle: expected one ICS55 PDK tarball"
  tar -xzf "${tarballs[0]}" --strip-components 1 -C "$bundle_root/pdk" ||
    nightly_die "bundle: could not unpack the ICS55 PDK tarball"
  [[ -f "$bundle_root/pdk/VERSION" && "$(<"$bundle_root/pdk/VERSION")" == ics55-v2 ]] ||
    nightly_die "bundle: expected the ICS55 9T main PDK"
  tarballs=("$assets"/ECOS-Studio_*.AppImage)
  [ ${#tarballs[@]} -ge 1 ] || nightly_die "bundle: no ecos-studio AppImage available"
  cp "${tarballs[@]}" "$bundle_root/studio/"
  chmod +x "$bundle_root"/studio/*.AppImage
}
