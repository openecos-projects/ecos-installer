{
  pkgs,
  lib,
  publish,
  loadModel,
  text,
  toolchain,
  locks,
  publishDecide,
}:

let
  model = loadModel {
    rules = toolchain;
    inherit locks;
  };
  older = builtins.replaceStrings [ model.ecc.version ] [ "0.1.0-alpha.10" ] text;
  sameVerDiff = builtins.replaceStrings [ "MIN_GLIBC_MAJOR=\"2\"" ] [ "MIN_GLIBC_MAJOR=\"9\"" ] text;
  malformed = "not an installer\n";
  rejectDiff = builtins.tryEval (
    publish.decide {
      currentLatest = text;
      candidate = sameVerDiff;
    }
  );
  rejectMalformed = builtins.tryEval (
    publish.decide {
      currentLatest = malformed;
      candidate = text;
    }
  );
  rejectMalformedCandidate = builtins.tryEval (
    publish.decide {
      currentLatest = null;
      candidate = malformed;
    }
  );
in
assert
  publish.decide {
    currentLatest = null;
    candidate = text;
  } == "advance";
assert
  publish.decide {
    currentLatest = text;
    candidate = older;
  } == "keep";
assert
  publish.decide {
    currentLatest = text;
    candidate = text;
  } == "keep";
assert !rejectDiff.success;
assert !rejectMalformed.success;
assert !rejectMalformedCandidate.success;
assert
  publish.versionedKey "v0.1.0-alpha.11" 1 == "installers/ecc/v0.1.0-alpha.11/r1/ecc-installer.sh";
assert
  publish.decide {
    currentLatest = ''ECC_VERSION="1.0.0"'';
    candidate = ''
      ECC_VERSION="1.0.0"
      INSTALLER_REVISION="2"'';
  } == "advance";
assert
  publish.decide {
    currentLatest = ''
      ECC_VERSION="1.0.0"
      INSTALLER_REVISION="10"'';
    candidate = ''
      ECC_VERSION="1.0.0"
      INSTALLER_REVISION="2"'';
  } == "keep";
assert publish.latestKey == "installers/ecc/latest/ecc-installer.sh";
pkgs.runCommand "ecos-release-publish-check" { } ''
  set -euo pipefail
  work="$(mktemp -d)"
  trap 'rm -rf "$work"' EXIT
  # nix-instantiate wants a writable state dir; the sandbox's /nix/var is
  # read-only.
  export NIX_STATE_DIR="$work/nixstate"
  mkdir -p "$NIX_STATE_DIR"
  # The publish-decide CLI evaluates nix/tools/decide-cli.nix at run time; this
  # covers its import graph (lib/semver.nix, lib/publish.nix), which the
  # pure-eval tests above cannot reach.
  printf 'ECC_VERSION="0.1.0-alpha.11"\n' >"$work/cur.sh"
  printf 'ECC_VERSION="0.1.0-alpha.12"\n' >"$work/cand.sh"
  test "$(${publishDecide}/bin/publish-decide "$work/cur.sh" "$work/cand.sh")" = "advance"
  test "$(${publishDecide}/bin/publish-decide "$work/cand.sh" "$work/cur.sh")" = "keep"
  test "$(${publishDecide}/bin/publish-decide "" "$work/cand.sh")" = "advance"
  # A malformed candidate is rejected even with no current latest to compare.
  printf 'garbage\n' >"$work/bad.sh"
  if ${publishDecide}/bin/publish-decide "" "$work/bad.sh" >/dev/null 2>&1; then
    exit 1
  fi
  echo ok > "$out"
''
