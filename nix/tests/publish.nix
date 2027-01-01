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
  currentDirect = ''ECC_VERSION="${model.ecc.version}"'';
  bootstrap = revision: ''
    ECC_VERSION="1.0.0"
    INSTALLER_REVISION="${toString revision}"
    PDK_SCHEMA="ics55-v2"
    url=https://example.org/v1/bootstrap/ecosup-linux-x86_64
  '';
  bootstrapVersion = version: revision: ''
    ECC_VERSION="${version}"
    INSTALLER_REVISION="${toString revision}"
    PDK_SCHEMA="ics55-v2"
    url=https://example.org/v1/bootstrap/ecosup-linux-x86_64
  '';
  rejected = candidate: !(builtins.tryEval (publish.decide { inherit candidate; })).success;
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
      candidate = builtins.replaceStrings [ "ECC_VERSION=" ] [ "NO_VERSION=" ] text;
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
assert rejected currentDirect;
assert rejected (text + ''PDK_SCHEMA="ics55-v2"'');
assert rejected (builtins.replaceStrings [ "ics55-v2" ] [ "unrelated" ] text);
assert rejected (builtins.replaceStrings [ "/v1/bootstrap/ecosup-linux-x86_64" ] [ "/old" ] text);
assert
  publish.decide {
    currentLatest = currentDirect;
    candidate = text;
  } == "advance";
assert
  publish.versionedKey "v0.1.0-alpha.11" 1 == "installers/ecc/v0.1.0-alpha.11/r1/ecc-installer.sh";
assert
  publish.decide {
    currentLatest = ''ECC_VERSION="1.0.0"'';
    candidate = bootstrap 2;
  } == "advance";
assert
  publish.decide {
    currentLatest = bootstrap 10;
    candidate = bootstrap 2;
  } == "keep";
assert
  publish.decide {
    currentLatest = bootstrapVersion "0.2.0-alpha.2" 1;
    candidate = bootstrapVersion "0.2.0-alpha.2.post1" 1;
  } == "advance";
assert
  publish.decide {
    currentLatest = bootstrapVersion "0.2.0-alpha.2.post1" 1;
    candidate = bootstrapVersion "0.2.0-alpha.2" 1;
  } == "keep";
assert
  publish.decide {
    currentLatest = bootstrapVersion "0.2.0-alpha.2.post1" 1;
    candidate = bootstrapVersion "0.2.0-alpha.3" 1;
  } == "advance";
assert
  publish.decide {
    currentLatest = bootstrapVersion "0.2.0-alpha.2.post9" 1;
    candidate = bootstrapVersion "0.2.0-alpha.2.post10" 1;
  } == "advance";
assert
  publish.decide {
    currentLatest = bootstrapVersion "0.2.0-alpha.2.post10" 1;
    candidate = bootstrapVersion "0.2.0-alpha.2.post9" 1;
  } == "keep";
assert
  publish.decide {
    currentLatest = bootstrapVersion "0.2.0-alpha.2.post2" 1;
    candidate = bootstrapVersion "0.2.0-alpha.2.post10" 1;
  } == "advance";
assert
  publish.decide {
    currentLatest = bootstrapVersion "0.2.0-alpha.2.post10" 1;
    candidate = bootstrapVersion "0.2.0-alpha.2.post2" 1;
  } == "keep";
assert
  publish.decide {
    currentLatest = bootstrapVersion "0.2.0-alpha.2.post9223372036854775807" 1;
    candidate = bootstrapVersion "0.2.0-alpha.2.post9223372036854775808" 1;
  } == "advance";
assert
  publish.decide {
    currentLatest = bootstrapVersion "0.2.0-alpha.2.post9223372036854775808" 1;
    candidate = bootstrapVersion "0.2.0-alpha.2.post9223372036854775807" 1;
  } == "keep";
assert
  publish.versionedKey "v0.2.0-alpha.2.post1" 1
  == "installers/ecc/v0.2.0-alpha.2.post1/r1/ecc-installer.sh";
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
  cp ${pkgs.writeText "older-bootstrap" older} "$work/cur.sh"
  cp ${pkgs.writeText "current-bootstrap" text} "$work/cand.sh"
  test "$(${publishDecide}/bin/publish-decide "$work/cur.sh" "$work/cand.sh")" = "advance"
  test "$(${publishDecide}/bin/publish-decide "$work/cand.sh" "$work/cur.sh")" = "keep"
  test "$(${publishDecide}/bin/publish-decide "" "$work/cand.sh")" = "advance"
  printf 'ECC_VERSION="${model.ecc.version}"\n' >"$work/direct.sh"
  test "$(${publishDecide}/bin/publish-decide "$work/direct.sh" "$work/cand.sh")" = "advance"
  if ${publishDecide}/bin/publish-decide "" "$work/direct.sh" >/dev/null 2>&1; then
    echo "accepted a direct installer for publication" >&2
    exit 1
  fi
  # A malformed candidate is rejected even with no current latest to compare.
  sed '/^ECC_VERSION=/d' "$work/cand.sh" >"$work/bad.sh"
  if ${publishDecide}/bin/publish-decide "" "$work/bad.sh" >/dev/null 2>&1; then
    exit 1
  fi
  echo ok > "$out"
''
