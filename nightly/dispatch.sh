# Entry point of the nightly-build app (nix run .#nightly-build -- <target>).
# Concatenated after nightly/lib/common.sh and the recipe files, so every
# nightly_* function is already defined.
set -euo pipefail
# Propagate errexit into command substitutions (off by default); several
# helpers run multi-step logic inside $() and must abort on the first
# failing step instead of continuing with empty values.
shopt -s inherit_errexit
# Locale-independent ordering for the SemVer string comparisons.
export LC_ALL=C

nightly_usage() {
  cat >&2 <<'EOF'
usage: nightly-build <all|ecc|ecc-placeopt|ecc-sizer|kepler-formal|ecos-studio|pdk|release|latest>

Stage the selected tools and a dated release plan. The separate publisher
verifies all objects, runs the combination gate and signs the channel.
NIGHTLY_PREVIOUS must contain the verified previous snapshot ({} on bootstrap).
NIGHTLY_BUNDLE=1 builds optional legacy archives with the all target.
environment:
  GH_TOKEN              required; contents:read for staging, write for latest
  NIGHTLY_ASSETS_DIR    required for builds and release; absolute path of the
                        run's asset staging directory (not needed for latest)
  NIGHTLY_READ_TOKEN    read-only token with Actions:read on ecc and
                        ecc-placeopt (or ecc-sizer for legacy staging)
  NIGHTLY_RECIPE_TREE   recipe tree hash for the skip check (default: the
                        caller's HEAD:nightly, else "unknown" = never skip)
  NIGHTLY_FORCE=1       build even when a nightly already covers HEAD
  NIGHTLY_SUFFIX=N      integer >= 2 overriding the same-day rerun suffix
                        (default: auto-increment past any colliding tag)
  NIGHTLY_DATE=YYYYMMDD override the tag's date stamp
  NIGHTLY_RELEASE_REPO  publish target (default openecos-projects/
                        ecos-installer)
EOF
}

nightly_target="${1:-}"
case "$nightly_target" in
-h | --help | help)
  nightly_usage
  exit 0
  ;;
all | ecc | ecc-placeopt | ecc-sizer | kepler-formal | ecos-studio | pdk | release | latest) ;;
*)
  nightly_usage
  exit 1
  ;;
esac

# Move the tokens out of the environment: third-party build code (containers,
# make, pnpm) must not inherit them. Kept as unexported shell variables
# (subshells still see them); gh calls go through the nightly_gh* wrappers,
# which receive a token per invocation. The export attribute must be stripped
# explicitly: plain assignment preserves it when the caller exported the
# variable beforehand.
: "${GH_TOKEN:?nightly builds need GH_TOKEN on the release repository}"
# Used by nightly_gh (lib/common.sh) in this same concatenated script.
# shellcheck disable=SC2034
NIGHTLY_GH_TOKEN="$GH_TOKEN"
export -n NIGHTLY_GH_TOKEN
unset GH_TOKEN
if [ -n "${NIGHTLY_READ_TOKEN:-}" ]; then
  # shellcheck disable=SC2034
  NIGHTLY_DEPS_TOKEN="$NIGHTLY_READ_TOKEN"
  export -n NIGHTLY_DEPS_TOKEN
  unset NIGHTLY_READ_TOKEN
fi

case "$nightly_target" in
# Stage PlaceOpt before Studio so the AppImage can reuse this run's runtime.
all)
  nightly_recipe_ecc
  nightly_recipe_ecc_placeopt
  nightly_recipe_kepler_formal
  nightly_recipe_ecos_studio
  nightly_recipe_pdk
  nightly_recipe_release
  ;;
ecc)
  nightly_recipe_ecc
  nightly_recipe_release
  ;;
ecc-placeopt)
  nightly_recipe_ecc_placeopt
  nightly_recipe_release
  ;;
ecc-sizer)
  # Legacy staging only. New release plans always select PlaceOpt.
  nightly_recipe_ecc_sizer
  ;;
kepler-formal)
  nightly_recipe_kepler_formal
  nightly_recipe_release
  ;;
ecos-studio)
  nightly_recipe_ecos_studio
  nightly_recipe_release
  ;;
pdk)
  nightly_recipe_pdk
  nightly_recipe_release
  ;;
release)
  nightly_recipe_release
  ;;
latest)
  nightly_recipe_latest
  ;;
esac
