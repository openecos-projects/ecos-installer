{ lib, semver }:

let
  inherit (semver) parse compare;

  postDigits =
    ident:
    if builtins.isString ident then
      let
        m = builtins.match "post([1-9][0-9]*)" ident;
      in
      if m == null then null else builtins.head m
    else
      null;

  compareDigits =
    left: right:
    let
      lenCmp = lib.compare (builtins.stringLength left) (builtins.stringLength right);
    in
    if lenCmp != 0 then lenCmp else lib.compare left right;

  # PEP 440 post-releases of prereleases (e.g. 0.2.0-alpha.2.post10) share a
  # prerelease prefix with a numeric postN suffix; order postN numerically so
  # post10 advances past post9 without relaxing SemVer 2.0.0 elsewhere.
  compareRelease =
    left: right:
    let
      leftLen = builtins.length left.prerelease;
      rightLen = builtins.length right.prerelease;
      leftPost = if leftLen > 0 then postDigits (builtins.elemAt left.prerelease (leftLen - 1)) else null;
      rightPost =
        if rightLen > 0 then postDigits (builtins.elemAt right.prerelease (rightLen - 1)) else null;
      leftBase = left // {
        prerelease = lib.init left.prerelease;
      };
      rightBase = right // {
        prerelease = lib.init right.prerelease;
      };
    in
    if leftPost != null && rightPost != null && compare leftBase rightBase == 0 then
      compareDigits leftPost rightPost
    else
      compare left right;

  revision =
    text:
    let
      lines = builtins.filter (lib.hasPrefix "INSTALLER_REVISION=") (lib.splitString "\n" text);
      m = builtins.match ''INSTALLER_REVISION="(0|[1-9][0-9]*)"'' (builtins.head lines);
    in
    if lines == [ ] then
      0
    else if builtins.length lines != 1 || m == null then
      throw "invalid INSTALLER_REVISION"
    else
      lib.toInt (builtins.head m);

  versionedKey = tag: rev: "installers/ecc/${tag}/r${toString rev}/ecc-installer.sh";
  latestKey = "installers/ecc/latest/ecc-installer.sh";

  versionedHeaders = {
    Content-Type = "text/x-sh";
    Content-Disposition = "inline";
    Cache-Control = "public, max-age=31536000, immutable";
  };

  latestHeaders = {
    Content-Type = "text/x-sh";
    Content-Disposition = "inline";
    Cache-Control = "no-cache";
  };

  extractVersion =
    text:
    let
      lines = lib.splitString "\n" text;
      matches = builtins.filter (l: lib.hasPrefix "ECC_VERSION=\"" l) lines;
      line =
        if matches == [ ] then
          throw "installer is missing ECC_VERSION assignment"
        else
          builtins.head matches;
      m = builtins.match "ECC_VERSION=\"([^\"]+)\"" line;
    in
    if m == null then throw "installer is missing ECC_VERSION assignment" else builtins.head m;
  decide =
    {
      currentLatest ? null,
      candidate,
    }:
    let
      # Parse the candidate first so a malformed version is rejected even on
      # the no-current branch instead of sailing straight to advance. seq
      # forces the parse under Nix's laziness.
      incoming = parse (extractVersion candidate);
      schemas = builtins.filter (lib.hasPrefix "PDK_SCHEMA=") (lib.splitString "\n" candidate);
    in
    # An existing direct installer can still be replaced. Only new
    # candidates must delegate to ecosup for signed ICS55 9T snapshots.
    if
      schemas != [ ''PDK_SCHEMA="ics55-v2"'' ]
      || !(lib.hasInfix "/v1/bootstrap/ecosup-linux-x86_64" candidate)
    then
      throw "expected an ecosup bootstrapper for a signed ics55-v2 snapshot"
    else if currentLatest == null then
      builtins.seq incoming (builtins.seq (revision candidate) "advance")
    else
      let
        currentVersion =
          let
            v = extractVersion currentLatest;
          in
          parse v;
        versionCmp = compareRelease incoming currentVersion;
        cmp =
          if versionCmp == 0 then lib.compare (revision candidate) (revision currentLatest) else versionCmp;
      in
      if cmp < 0 then
        "keep"
      else if cmp == 0 && currentLatest == candidate then
        "keep"
      else if cmp == 0 then
        throw "latest installer bytes do not match this version"
      else
        "advance";
in
{
  inherit
    versionedKey
    latestKey
    versionedHeaders
    latestHeaders
    extractVersion
    decide
    ;
}
