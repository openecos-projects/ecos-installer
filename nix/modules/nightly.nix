# Nightly build domain: the nightly-build app (nix run .#nightly-build --
# <tool>) and its static checks.
#
# nix only provides the orchestration tools (git/gh/jq/curl); the builds run
# each tool's native recipe (container or runner toolchain) so published
# artifacts never reference /nix/store. The recipes live in
# ../../nightly/scripts/ and share nightly/lib/common.sh; dispatch.sh is the
# entry point.
{ ... }:

{
  perSystem =
    {
      config,
      pkgs,
      lib,
      ...
    }:
    let
      # The PDK package set (base git archive + release packages with dest
      # paths, plus the installer's validation file list) is single-sourced
      # in toolchain.toml; the pdk recipe consumes this projection.
      toolchain = config.ecos.toolchain;
      # Validated model view of the [nightly] section (regex self-checked at
      # eval time in model.nix); injecting the raw toolchain.nightly values
      # would bypass that check.
      nightlyModel = config.ecos.model.nightly;
      pdk = config.ecos.model.pdk;
      pdkManifest = pkgs.writeText "nightly-pdk-manifest.json" (
        builtins.toJSON {
          inherit (pdk) version;
          base = { inherit (pdk.base) url sha256 stripPrefix; };
          packages = map (p: {
            inherit (p)
              name
              url
              dest
              sha256
              ;
          }) pdk.assets;
          verifyPaths = [
            pdk.techLef
            "VERSION"
          ]
          ++ pdk.cellLefs
          ++ pdk.libertyFiles
          ++ pdk.rcxFiles;
        }
      );

      # Bundle manifest template (ecos-manifest.toml) shipped inside the
      # nightly bundle describes its extracted trees. Managed installations
      # use the signed snapshot for the same tag. The PDK lists are the same
      # toolchain.toml projection the pdk recipe consumes; the runtime
      # values (tag, per-tool version/commit) stay as @NIGHTLY_*@
      # placeholders for release.sh to substitute. Arrays stay on one line
      # and placeholders sit inside TOML strings, so the template itself is
      # valid TOML -- verified by the fromTOML deepSeq below.
      bundleManifestText =
        let
          # The installer's awk parser accepts only [^"\] inside strings and
          # so does this template: a PDK path with a quote or backslash fails
          # the build here instead of producing a manifest the installer
          # would reject as malformed. (requireRelative allows both, and the
          # fromTOML deepSeq below would catch an unescaped quote anyway, but
          # with an opaque parse error.)
          quote =
            s:
            if builtins.match ''[^"\\]*'' s == null then
              throw "nightly bundle manifest: PDK path is not TOML-safe: ${s}"
            else
              ''"${s}"'';
          list = xs: "[ ${lib.concatStringsSep ", " (map quote xs)} ]";
          toolPlaceholder = tool: lib.toUpper (builtins.replaceStrings [ "-" ] [ "_" ] tool);
          toolSection = tool: ''
            [tools.${tool}]
            version = "@NIGHTLY_${toolPlaceholder tool}_VERSION@"
            commit = "@NIGHTLY_${toolPlaceholder tool}_COMMIT@"
          '';
        in
        ''
          # Machine-readable manifest of this ECOS nightly bundle.
          # Generated at publish time. Do not edit.
          tag = "@NIGHTLY_TAG@"
        ''
        + lib.concatMapStringsSep "\n" toolSection [
          "ecc"
          "ecc-placeopt"
          "kepler-formal"
          "ecos-studio"
          "pdk"
        ]
        + ''
          [pdk]
          tech_lef = ${quote toolchain.pdk.tech_lef}
          cell_lefs = ${list toolchain.pdk.cell_lefs}
          liberty_files = ${list toolchain.pdk.liberty_files}
        '';

      bundleManifestParsed = builtins.fromTOML bundleManifestText;

      bundleManifestTemplate = pkgs.writeText "ecos-manifest.toml.in" (
        builtins.deepSeq bundleManifestParsed bundleManifestText
      );

      nightlyBuild = pkgs.writeShellApplication {
        name = "nightly-build";
        runtimeInputs = [
          pkgs.coreutils
          pkgs.curl
          pkgs.findutils
          pkgs.gawk
          pkgs.gh
          pkgs.git
          pkgs.gnugrep
          pkgs.gnused
          pkgs.jq
          # Build tooling for the ecos-studio recipe. These never leak into
          # the artifact: the AppImage embeds Electron's own runtime, and the
          # agent bundle is built with uv's managed Python. (ecos-studio
          # pins Node 23.11.0 in its .nvmrc; 23 is EOL, so the recipe uses
          # the closest supported LTS.)
          pkgs.nodejs_24
          pkgs.pnpm_11
          pkgs.uv
        ];
        text = ''
          # Single source of truth for the nightly tag shape (toolchain.toml
          # [nightly] tag_re); the installer gets the same value as its
          # NIGHTLY_TAG_RE placeholder, and common.sh refuses to run without
          # it. Must precede the readFile of common.sh.
          NIGHTLY_TAG_BODY_RE=${lib.escapeShellArg nightlyModel.tagRe}
          ${builtins.readFile ../../nightly/lib/common.sh}
          # The PDK manifest projected from toolchain.toml (single source of
          # truth for the package set and validation paths).
          NIGHTLY_PDK_MANIFEST=${pdkManifest}
          # The bundle manifest template; release.sh substitutes the
          # @NIGHTLY_*@ placeholders and ships it as ecos-manifest.toml.
          ECC_OSS_LOCK=${pkgs.writeShellScript "ecc-oss-lock" ''exec ${pkgs.python3}/bin/python3 ${../tools}/ecc-oss-lock.py "$@"''}
          NIGHTLY_BUNDLE_MANIFEST_TEMPLATE=${bundleManifestTemplate}
          # The CLI bundle (no Studio AppImage) published alongside the full
          # one; release.sh tars it under this name.
          NIGHTLY_CLI_BUNDLE_NAME=${lib.escapeShellArg nightlyModel.cliBundleName}
          ${builtins.readFile ../../nightly/scripts/ecc.sh}
          ${builtins.readFile ../../nightly/scripts/ecc-placeopt.sh}
          ${builtins.readFile ../../nightly/scripts/ecc-sizer.sh}
          ${builtins.readFile ../../nightly/scripts/kepler-formal.sh}
          ${builtins.readFile ../../nightly/scripts/pdk.sh}
          ${builtins.readFile ../../nightly/scripts/ecos-studio.sh}
          ${builtins.readFile ../../nightly/scripts/latest.sh}
          ${builtins.readFile ../../nightly/scripts/release.sh}
          ${builtins.readFile ../../nightly/dispatch.sh}
        '';
      };
    in
    {
      apps.nightly-build = {
        type = "app";
        program = "${nightlyBuild}/bin/nightly-build";
      };

      checks.nightly-latest =
        pkgs.runCommand "ecos-release-nightly-latest-check"
          {
            nativeBuildInputs = [
              pkgs.bash
              pkgs.coreutils
              pkgs.gnugrep
              pkgs.gnused
              pkgs.jq
              pkgs.python3
            ];
          }
          ''
            python3 ${../tests/nightly-latest.py} ${../../nightly}
            echo ok > "$out"
          '';

      # writeShellApplication shellchecks the concatenated app; this check
      # lints each source file in isolation so failures point at a file.
      checks.nightly-syntax =
        pkgs.runCommand "ecos-release-nightly-syntax-check"
          {
            nativeBuildInputs = [
              pkgs.bash
              pkgs.jq
              pkgs.shellcheck
            ];
          }
          ''
            set -euo pipefail
            for f in ${../../nightly}/lib/*.sh ${../../nightly}/scripts/*.sh ${../../nightly}/dispatch.sh; do
              bash -n "$f"
              # The files are fragments concatenated into the app, so they have
              # no shebang; tell shellcheck the dialect explicitly.
              shellcheck -s bash "$f"
            done

            # Unit-test the bash SemVer comparison used to pick the nightly
            # base version (lib/semver.nix has its own nix-side tests).
            # common.sh requires the tag regex to be injected (single-sourced
            # from toolchain.toml).
            export NIGHTLY_TAG_BODY_RE=${lib.escapeShellArg nightlyModel.tagRe}
            source ${../../nightly}/lib/common.sh
            source ${../../nightly}/scripts/ecos-studio.sh
            # Studio must receive a verified, runnable binary without credentials.
            (
              cd "$(mktemp -d)"
              unset GH_TOKEN ECOSUP_BIN NIGHTLY_SITE_DIR
              NIGHTLY_GH_TOKEN=fixture
              asset=ecosup-linux-x86_64
              mkdir -p site/v1/bootstrap
              printf '#!${pkgs.bash}/bin/bash\n[[ $1 == --version && ! -v GH_TOKEN && ! -v NIGHTLY_GH_TOKEN ]]\n' > "$asset"
              sha256sum "$asset" > "$asset.sha256"
              cp "$asset" "$asset.sha256" site/v1/bootstrap/
              gh() { nightly_die "unexpected download"; }
              (
                nightly_studio_stage_ecosup "$PWD"
                bash -c 'test "$ECOSUP_BIN" = "$PWD/ecosup/$1" && "$ECOSUP_BIN" --version' _ "$asset"
              )
              chmod +x "$asset"
              (
                ECOSUP_BIN="./$asset"
                nightly_studio_stage_ecosup "$PWD"
                test "$ECOSUP_BIN" -ef "$asset"
              )
              for bad in "$(sha256sum "$asset" | sed 's|  |  ../|')" "$(printf '%064d  %s' 0 "$asset")"; do
                echo "$bad" > "site/v1/bootstrap/$asset.sha256"
                if ( nightly_studio_stage_ecosup "$(mktemp -d)" ) 2>/dev/null; then
                  nightly_die "accepted invalid ecosup checksum"
                fi
              done

              # An incomplete release must be discarded before the artifact
              # download. Ignore green PRs and pushes on other branches.
              NIGHTLY_SITE_DIR="$PWD/empty"
              gh() {
                local dir="''${!#}"
                test "$GH_TOKEN" = fixture || nightly_die "missing gh token"
                case "$1 $2" in
                  "release download") cp "$asset" "$dir/" ;;
                  "api repos/$NIGHTLY_RELEASE_REPO") echo trunk ;;
                  "api "*/publish-ecosup.yml/runs*)
                    echo '{"workflow_runs":[
                      {"id":1,"conclusion":"success","head_branch":"trunk","event":"pull_request"},
                      {"id":2,"conclusion":"success","head_branch":"other","event":"push"},
                      {"id":3,"conclusion":"failure","head_branch":"trunk","event":"push"},
                      {"id":4,"conclusion":"success","head_branch":"trunk","event":"workflow_dispatch"}
                    ]}' ;;
                  "run download")
                    test "$3" = 4 && test ! -e "$dir/$asset" || nightly_die "untrusted or mixed download"
                    cp "$asset" "$asset.sha256" "$dir/" ;;
                  *) nightly_die "unexpected gh call" ;;
                esac
              }
              nightly_studio_stage_ecosup "$(mktemp -d)"
              "$ECOSUP_BIN" --version
            )

            source ${../../nightly}/scripts/ecc.sh
            probe='{"version":"1.2.3","pdk_schema":"ics55-v2","supported_pdk_profiles":["ics55-9t-standard"]}'
            test "$(nightly_ecc_runtime_version <<<"$probe")" = 1.2.3
            for field in pdk_schema supported_pdk_profiles; do
              if jq "del(.$field)" <<<"$probe" | nightly_ecc_runtime_version; then
                echo "accepted ECC without $field" >&2
                exit 1
              fi
            done
            # The pipeline's default publish repo is the installer's [nightly]
            # repo: both name the same GitHub repository.
            test "$NIGHTLY_RELEASE_REPO" = ${lib.escapeShellArg nightlyModel.repo}
            t() { test "$(nightly_semver_compare "$1" "$2")" = "$3"; }
            t 0.1.0-alpha.12 0.1.0-alpha.13 -1
            t 0.1.0-alpha.9 0.1.0-alpha.10 -1
            t 0.1.0-alpha 0.1.0-alpha.1 -1
            t 0.1.0 0.1.0-alpha.13 1
            t 0.1.0-alpha.13 0.1.0 -1
            t 1.0.0 1.0.0 0
            t 1.0.0-alpha 1.0.0-alpha.1 -1
            t 1.0.0-alpha.1 1.0.0-alpha.beta -1
            t 1.0.0-alpha.beta 1.0.0-beta -1
            # Nightlies sort above their prerelease base and below a plain
            # core base's stable release.
            t 0.1.0-alpha.13-nightly.20261010.g3c23c6d 0.1.0-alpha.13 1
            t 0.5.1-nightly.20261010.g3c23c6d 0.5.1 -1
            t 0.1.0-alpha.13-nightly.20261010.g3c23c6d 0.1.0-alpha.13-nightly.20261010.g3c23c6d.2 -1
            # Numeric identifiers beyond int64 compare by length+lexical, not
            # arithmetic (2^64 is a legal SemVer numeric identifier).
            t 1.0.0-18446744073709551616 1.0.0-1 1
            t 1.0.0-1 1.0.0-18446744073709551616 -1
            # Arbitrary-precision increment, including carry and single
            # numeric prerelease identifiers.
            test "$(nightly_increment_decimal 9)" = 10
            test "$(nightly_increment_decimal 99)" = 100
            test "$(nightly_increment_decimal 18446744073709551615)" = 18446744073709551616
            # Tag ordering follows the tag's own SemVer, not API creation
            # order (backfills with NIGHTLY_DATE must not become "latest").
            sorted="$(
              printf '%s\n' \
                v0.1.0-nightly.20261010 \
                v0.1.0-nightly.20261011 \
                v0.1.0-nightly.20261010.2 | nightly_sort_tags_desc
            )"
            test "$sorted" = "$(printf '%s\n' v0.1.0-nightly.20261011 v0.1.0-nightly.20261010.2 v0.1.0-nightly.20261010)"

            # Wiring: every tool in NIGHTLY_TOOLS must have its recipe
            # function defined in nightly/scripts/ and reachable from the
            # dispatcher's all path (a missing call publishes a release
            # without that tool's assets and fails the publish stage).
            for tool in $NIGHTLY_TOOLS; do
              fn="nightly_recipe_$(printf '%s' "$tool" | tr '-' '_')"
              grep -q "^$fn() (" ${../../nightly}/scripts/*.sh
              grep -q "^  $fn\$" ${../../nightly}/dispatch.sh
            done
            # First-ever nightly on a tag-less repository: the base falls back
            # to 0.1.0 instead of dying silently (nightly_die's exit inside
            # $() defeats a trailing || true; the catch must be if/!).
            stubbin="$(mktemp -d)"
            # printf instead of a heredoc: nixfmt reindents the string,
            # which would move a heredoc terminator off column zero.
            printf '#!${pkgs.bash}/bin/bash\n# Emulates git ls-remote for a repository with no tags at all.\nif [ "$1" = "ls-remote" ]; then exit 0; fi\nexit 1\n' >"$stubbin/git"
            chmod +x "$stubbin/git"
            test "$(PATH="$stubbin:$PATH" NIGHTLY_DATE=20261011 NIGHTLY_RELEASE_REPO=x/y nightly_repo_tag)" = "v0.1.0-nightly.20261011"

            # A hard network failure still fails loudly, with the message.
            # (nightly_die's exit only aborts a $() subshell, so the negative
            # case must call through one for the if guard to see it.)
            printf '#!${pkgs.bash}/bin/bash\nexit 1\n' >"$stubbin/git"
            if got="$(PATH="$stubbin:$PATH" NIGHTLY_DATE=20261011 NIGHTLY_RELEASE_REPO=x/y nightly_repo_tag 2>&1)"; then
              echo "nightly_repo_tag survived a total ls-remote failure" >&2
              exit 1
            fi
            case "$got" in
            *"could not query tags"*) ;;
            *)
              echo "expected the query-failure message, got: $got" >&2
              exit 1
              ;;
            esac

            # Bundle assembly: every per-tool tarball lands in its
            # subdirectory with the top directory stripped (the PDK is
            # inside the bundle too), and the studio AppImage in studio/.
            tmpd="$(mktemp -d)"
            pdk_dir="icsprout55-pdk-${pdk.version}"
            mkdir -p "$tmpd/assets" "$tmpd/src/eccroot" "$tmpd/src/placeopt-top/bin" "$tmpd/src/kepler-top" "$tmpd/src/$pdk_dir/prtech"
            echo x >"$tmpd/src/eccroot/ecc"
            echo x >"$tmpd/src/placeopt-top/bin/ecc-placeopt"
            echo x >"$tmpd/src/kepler-top/kepler-formal"
            echo x >"$tmpd/src/$pdk_dir/prtech/tech.lef"
            echo ics55-v2 >"$tmpd/src/$pdk_dir/VERSION"
            tar -czf "$tmpd/assets/ecc-cli-linux-x86_64.tar.gz" -C "$tmpd/src/eccroot" .
            tar -czf "$tmpd/assets/ecc-placeopt-v1.0.0-nightly.20261012.gabcdef0-linux-x86_64-cpu.tar.gz" -C "$tmpd/src" placeopt-top
            tar -czf "$tmpd/assets/kepler-formal-0.5.0-nightly.20261012.gabcdef0-linux-x86_64.tar.gz" -C "$tmpd/src" kepler-top
            tar -czf "$tmpd/assets/$pdk_dir.tar.gz" -C "$tmpd/src" "$pdk_dir"
            echo x >"$tmpd/assets/ECOS-Studio_1.0.0-nightly.20261012.gabcdef0_x86_64.AppImage"
            nightly_assemble_bundle "$tmpd/assets" "$tmpd/out"
            test -f "$tmpd/out/ecc/ecc"
            test -f "$tmpd/out/ecc-placeopt/bin/ecc-placeopt"
            test -f "$tmpd/out/kepler-formal/kepler-formal"
            test -f "$tmpd/out/pdk/prtech/tech.lef"
            test -x "$tmpd/out/studio/ECOS-Studio_1.0.0-nightly.20261012.gabcdef0_x86_64.AppImage"
            rm "$tmpd/src/$pdk_dir/VERSION"
            tar -czf "$tmpd/assets/$pdk_dir.tar.gz" -C "$tmpd/src" "$pdk_dir"
            if ( nightly_assemble_bundle "$tmpd/assets" "$tmpd/unversioned" ) 2>/dev/null; then
              echo "bundle accepted an unversioned PDK" >&2
              exit 1
            fi

            # Bundle manifest: fixture substitution fills every @NIGHTLY_*@
            # placeholder and the PDK lists come through from toolchain.toml.
            export NIGHTLY_BUNDLE_MANIFEST_TEMPLATE=${bundleManifestTemplate}
            declare -A tool_version=() tool_commit=()
            for tool in $NIGHTLY_TOOLS; do
              tool_version[$tool]="1.0.0-nightly.20261012.gabcdef0"
              tool_commit[$tool]="0123456789abcdef0123456789abcdef01234567"
            done
            nightly_write_bundle_manifest "$tmpd/out" "v0.1.0-nightly.20261012"
            m="$tmpd/out/ecos-manifest.toml"
            test -f "$m"
            grep -q '^tag = "v0.1.0-nightly.20261012"$' "$m"
            grep -q '^version = "1.0.0-nightly.20261012.gabcdef0"$' "$m"
            # `! grep` cannot fail the build: set -e exempts negated commands.
            if grep -q '@NIGHTLY_' "$m"; then
              echo "unsubstituted placeholder survived in $m" >&2
              exit 1
            fi
            grep -q '^cell_lefs = \[ "' "$m"
            # Unsafe values are rejected instead of breaking the TOML quoting.
            # nightly_die exits, so the negative cases run in a subshell.
            mkdir -p "$tmpd/out2"
            tool_commit[ecc]='bad"value'
            if ( nightly_write_bundle_manifest "$tmpd/out2" "v0.1.0-nightly.20261013" ) 2>/dev/null; then
              echo "nightly_write_bundle_manifest accepted a quote in a value" >&2
              exit 1
            fi
            tool_commit[ecc]='bad\value'
            if ( nightly_write_bundle_manifest "$tmpd/out2" "v0.1.0-nightly.20261013" ) 2>/dev/null; then
              echo "nightly_write_bundle_manifest accepted a backslash in a value" >&2
              exit 1
            fi

            # The CLI bundle drops studio/ and keeps everything else,
            # including the manifest.
            echo "full bundle readme" >"$tmpd/out/README.md"
            nightly_pack_cli_bundle "$tmpd/out" "$tmpd/cli" "v0.1.0-nightly.20261012"
            test -f "$tmpd/cli/ecc/ecc"
            test -f "$tmpd/cli/ecos-manifest.toml"
            test ! -e "$tmpd/cli/studio"
            grep -q "CLI edition" "$tmpd/cli/README.md"
            grep -Fq 'ecosup install --channel nightly --version v0.1.0-nightly.20261012 --with-toolchain --pdk-profile standard' "$tmpd/cli/README.md"
            grep -Fq 'ecosup exec --profile cli -- ecc pdk verify --profile standard' "$tmpd/cli/README.md"
            # The hardlink copy shares inodes: rewriting the CLI README must
            # not truncate the full bundle's README in place.
            test "$(cat "$tmpd/out/README.md")" = "full bundle readme"
            test "$tmpd/cli/ecos-manifest.toml" -ef "$tmpd/out/ecos-manifest.toml"
            # The full bundle keeps its studio/.
            test -d "$tmpd/out/studio"
            echo ok > "$out"
          '';
    };
}
