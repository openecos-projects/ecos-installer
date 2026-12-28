{
  lib,
  pkgs,
  loadModel,
  registry,
  registryJson,
  toolchain,
  locks,
}:

let
  sources = {
    rules = toolchain;
    inherit locks;
  };
  model = loadModel sources;

  inherit (import ../../lib/testing.nix { inherit lib; })
    withRules
    withLocks
    withSection
    withLock
    withPkgs
    mapPkg
    ;

  tryModel = f: builtins.tryEval (loadModel (f sources));

  mustFail = name: outcome: {
    inherit name;
    ok = !outcome.success;
  };

  negativeCases = [
    (mustFail "incomplete-backend" (
      tryModel (
        withSection "ecc" (
          s:
          s
          // {
            requires = [
              "tool:yosys"
              "pdk:ics55"
            ];
          }
        )
      )
    ))
    (mustFail "unknown-section" (tryModel (withRules (t: t // { not_a_component = { }; }))))
    (mustFail "unknown-field" (tryModel (withSection "slang" (s: s // { post_install = [ ]; }))))
    (mustFail "retired-sha256-url" (
      tryModel (withSection "slang" (s: s // { sha256_url = "https://example.com/x.sha256"; }))
    ))
    (mustFail "retired-supplemental-assets" (
      tryModel (withSection "slang" (s: s // { supplemental_assets = [ ]; }))
    ))
    (mustFail "retired-version-field" (tryModel (withSection "slang" (s: s // { version = "11.0"; }))))
    (mustFail "missing-url" (
      tryModel (withLock "slang" (l: l // { src = builtins.removeAttrs l.src [ "url" ]; }))
    ))
    (mustFail "missing-sha256" (
      tryModel (withLock "slang" (l: builtins.removeAttrs l [ "sha256_hex" ]))
    ))
    (mustFail "missing-src-sha256" (
      tryModel (withLock "slang" (l: l // { src = builtins.removeAttrs l.src [ "sha256" ]; }))
    ))
    (mustFail "bad-sha256-format" (tryModel (withLock "slang" (l: l // { sha256_hex = "NOTHEX"; }))))
    (mustFail "non-positive-size" (tryModel (withLock "slang" (l: l // { size = 0; }))))
    (mustFail "orphan-lock" (tryModel (withLocks (l: l // { ghost = l.slang; }))))
    (mustFail "missing-lock" (tryModel (withLocks (l: builtins.removeAttrs l [ "slang" ]))))
    (mustFail "url-template-mismatch" (
      tryModel (
        withLock "slang" (
          l:
          l
          // {
            src = l.src // {
              url = "https://example.com/slang.tar.gz";
            };
          }
        )
      )
    ))
    (mustFail "unknown-version-map" (
      tryModel (withSection "slang" (s: s // { version_map = "bogus"; }))
    ))
    (mustFail "unknown-placeholder" (
      tryModel (withSection "slang" (s: s // { url_template = "https://example.com/{bogus}/s.tar.gz"; }))
    ))
    (mustFail "unknown-src-field" (
      tryModel (
        withSection "slang" (
          s:
          s
          // {
            src = s.src // {
              gitlab = "x/y";
            };
          }
        )
      )
    ))
    (mustFail "two-src-families" (
      tryModel (
        withSection "slang" (
          s:
          s
          // {
            src = s.src // {
              manual = "11.0";
            };
          }
        )
      )
    ))
    (mustFail "unknown-category" (tryModel (withSection "slang" (s: s // { category = "compiler"; }))))
    (mustFail "all-platform-tool" (
      tryModel (withSection "slang" (s: s // { platform = "all-platform"; }))
    ))
    (mustFail "dangling-requires" (
      tryModel (withSection "slang" (s: s // { requires = [ "tool:nope" ]; }))
    ))
    (mustFail "malformed-requires" (
      tryModel (withSection "slang" (s: s // { requires = [ "yosys" ]; }))
    ))
    (mustFail "mutable-latest-on-pinned-tool" (
      tryModel (withLock "slang" (l: l // { version = "latest"; }))
    ))
    (mustFail "latest-url-on-pinned-tool" (
      tryModel (
        withLock "verilator" (
          l:
          l
          // {
            src = l.src // {
              url = "https://example.com/verilator-latest.tar.gz";
            };
          }
        )
      )
    ))
    (mustFail "non-versioned-sidecar" (
      tryModel (withSection "slang" (s: s // { metadata_url = "https://example.com/slang-11.0.json"; }))
    ))
    (mustFail "oss-registry-name" (tryModel (withSection "oss_cad_suite" (s: s // { name = "oss"; }))))
    (mustFail "pkg-unknown-kind" (
      tryModel (withPkgs (pkgs: [ (builtins.head pkgs // { kind = "archive"; }) ] ++ builtins.tail pkgs))
    ))
    (mustFail "dangling-pkg-reference" (
      tryModel (
        withSection "pdk" (
          p:
          p
          // {
            requires = [
              "pdk_pkg:icsprout55-base"
              "pdk_pkg:does_not_exist"
            ];
          }
        )
      )
    ))
    (mustFail "orphan-pkg" (
      tryModel (
        withSection "pdk" (
          p:
          p
          // {
            requires = builtins.filter (dep: dep != "pdk_pkg:ICsprout55_SC9T_BASIC_SVT_gds") p.requires;
          }
        )
      )
    ))
    (mustFail "two-base-packages" (tryModel (withPkgs (pkgs: [ (builtins.head pkgs) ] ++ pkgs))))
    (mustFail "zero-base-packages" (
      tryModel (
        withRules (
          t:
          let
            noBase = builtins.filter (pkg: pkg.kind != "base") t.pdk_pkg;
          in
          t
          // {
            pdk_pkg = noBase;
            pdk = t.pdk // {
              requires = map (pkg: "pdk_pkg:${pkg.id}") noBase;
            };
          }
        )
      )
    ))
    (mustFail "base-with-dest" (
      tryModel (
        withPkgs (pkgs: [ (builtins.head pkgs // { dest = " somewhere"; }) ] ++ builtins.tail pkgs)
      )
    ))
    (mustFail "absolute-dest" (
      tryModel (
        withPkgs (mapPkg "ICsprout55_SC9T_BASIC_HVT_liberty_nldm" (pkg: pkg // { dest = "/absolute"; }))
      )
    ))
    (mustFail "traversal-dest" (
      tryModel (
        withPkgs (mapPkg "ICsprout55_SC9T_BASIC_HVT_liberty_nldm" (pkg: pkg // { dest = "../evil"; }))
      )
    ))
    (mustFail "same-dest-same-kind" (
      tryModel (
        withPkgs (
          mapPkg "ICsprout55_SC9T_BASIC_LVT_liberty_nldm" (
            pkg: pkg // { dest = "IP/STD_cell/ICsprout55_SC9T_BASIC_HVT"; }
          )
        )
      )
    ))
    (mustFail "liberty-outside-dests" (
      tryModel (withSection "pdk" (p: p // { liberty_files = [ "somewhere_else/not_covered.lib" ]; }))
    ))
    (mustFail "pdk-version-disagree" (
      tryModel (withLock "icsprout55-base" (l: l // { version = "v9.9.9"; }))
    ))
    (mustFail "pdk-off-main" (
      tryModel (
        withSection "pdk" (
          p:
          p
          // {
            src = p.src // {
              branch = "experimental";
            };
          }
        )
      )
    ))
    (mustFail "kit-pin-mismatch" (
      tryModel (
        withSection "mpc-user-kit" (m: m // { src.manual = "0000000000000000000000000000000000000000"; })
      )
    ))
    (mustFail "kit-branch-update" (
      tryModel (
        withSection "mpc-user-kit" (m: m // { update_source = toolchain.mpc-frame.update_source; })
      )
    ))
    (mustFail "bad-update-source-type" (
      tryModel (
        withSection "mpc-frame" (
          m:
          m
          // {
            update_source = {
              type = "gitlab_branch";
              branch = "main";
            };
          }
        )
      )
    ))
    (mustFail "bad-update-source-field" (
      tryModel (
        withSection "mpc-frame" (
          m:
          m
          // {
            update_source = {
              type = "github_branch";
              branch = "main";
              commit = "x";
            };
          }
        )
      )
    ))
  ];

  eccVersions = (builtins.head (builtins.filter (t: t.name == "ecc") registry.tools)).versions;
  supported = builtins.fromJSON (builtins.readFile ../modules/core/ecc-supported.json);
  pdkVersions = (builtins.head registry.pdks).versions;
  pdkVersion = lib.last pdkVersions;
  pdkPlatform = pdkVersion.platforms.all-platform;
  mpcVersion = builtins.head ((builtins.head registry.mpcs).versions);

  # Positive shape assertions on the projected attrset (the jq block below
  # re-checks the rendered JSON file).
  registryChecks = {
    schemaVersion = registry.schema_version == 2;
    counts =
      builtins.length registry.tools == 15
      && builtins.length registry.pdks == 1
      && builtins.length registry.mpcs == 2;
    singleVersion = builtins.all (entity: builtins.length entity.versions == 1) (
      (builtins.filter (t: t.name != "ecc") registry.tools) ++ registry.mpcs
    );
    supportedEcc =
      let
        ids = map (v: v.version) eccVersions;
      in
      builtins.head ids == model.ecc.version
      && ids == lib.unique ids
      && builtins.all (
        v:
        builtins.any (
          entry:
          entry.version == v.version
          && entry.requires == v.requires
          && entry.platforms.linux-x86_64.sha256 == v.platforms.linux-x86_64.sha256
          && entry.platforms.linux-x86_64.size == v.platforms.linux-x86_64.size
        ) eccVersions
      ) supported;
    frontendSnapshots = builtins.all (
      t:
      let
        p = (builtins.head t.versions).platforms.linux-x86_64;
      in
      lib.hasPrefix "https://release.openecos.com/v1/objects/sha256/${p.sha256}/" p.url
      && !(p ? metadata_url)
    ) (builtins.filter (t: lib.hasPrefix "ecc-fe" t.name) registry.tools);
    profiles =
      registry.default_pdk_profile == "ics55-9t-standard"
      && registry.pdk_schema == "ics55-v2"
      && builtins.length registry.pdk_profiles.ics55-9t-ccs == 9;
    completeBackend =
      model.ecc.tool.requires == [
        "tool:yosys"
        "tool:ecc-placeopt"
        "tool:kepler-formal"
        "pdk:ics55"
      ]
      && builtins.all (
        v: builtins.elem v.version (map (s: s.version) supported) || v.requires == toolchain.ecc.requires
      ) eccVersions;
    allEntitiesPresent =
      builtins.sort builtins.lessThan (map (t: t.name) registry.tools) == [
        "ecc"
        "ecc-fe"
        "ecc-fe-cpu-rtl"
        "ecc-fe-difftest-ref"
        "ecc-fe-examples"
        "ecc-fe-soc-ysyx-am"
        "ecc-placeopt"
        "ecc-sizer"
        "ecos-agent"
        "kepler-formal"
        "riscv-toolchain"
        "slang"
        "surfer"
        "verilator"
        "yosys"
      ]
      && map (p: p.id) registry.pdks == [ "ics55" ]
      &&
        map (m: m.id) registry.mpcs == [
          "mpc-frame"
          "mpc-user-kit"
        ];
    yosysProjectsFromOss = builtins.any (
      t: t.name == "yosys" && (builtins.head t.versions).version == model.ossCadSuite.version
    ) registry.tools;
    publicPdkVersions = map (entry: entry.version) pdkVersions == [ model.pdk.version ];
    pinnedMainPdk = builtins.match "[0-9a-f]{40}" pdkVersion.version != null;
    pdkPackagesShape =
      let
        expectedKeys = [
          "cnb_url"
          "dest"
          "path"
          "sha256"
          "size"
          "url"
        ];
      in
      builtins.length pdkPlatform.packages == 7
      && builtins.all (pkg: builtins.attrNames pkg == expectedKeys) pdkPlatform.packages
      && pdkPlatform ? url
      && pdkPlatform ? sha256
      && pdkPlatform ? size
      && pdkPlatform ? strip_prefix;
    pdkBaseFrozen =
      lib.hasPrefix "https://release.openecos.com/v1/objects/sha256/${pdkPlatform.sha256}/" pdkPlatform.url
      && pdkPlatform.mirrors == [ { url = model.pdk.base.url; } ]
      && !(pdkPlatform ? cnb_url)
      && !(pdkPlatform ? cnb_sha256)
      && !(pdkPlatform ? cnb_strip_prefix);
    toolCnbMirrors =
      builtins.sort builtins.lessThan (
        map (t: t.name) (
          builtins.filter (t: (builtins.head t.versions).platforms.linux-x86_64 ? cnb_url) registry.tools
        )
      ) == [
        "ecc"
        "ecc-placeopt"
        "ecc-sizer"
        "kepler-formal"
      ];
    # The emitted mirror URLs resolve exactly from the locked model.
    toolCnbUrlsMatchModel =
      let
        byName = builtins.listToAttrs (map (t: lib.nameValuePair t.name t) registry.tools);
        entry = n: (builtins.head byName.${n}.versions).platforms.linux-x86_64;
      in
      (entry "ecc").cnb_url == model.ecc.cnbUrl
      && (entry "ecc-placeopt").cnb_url == model.toolsByName.ecc-placeopt.cnbUrl
      && (entry "ecc-sizer").cnb_url == model.sizer.cnbUrl
      && lib.hasPrefix "https://release.openecos.com/v1/objects/sha256/" (entry "yosys").url
      && (entry "kepler-formal").cnb_url == model.toolsByName."kepler-formal".cnbUrl;
    # Per-source overrides remain confined to the transitional upstream view.
    cnbFieldsAbsentWhereUnexpected =
      !(mpcVersion.platforms.all-platform ? cnb_url)
      && !(mpcVersion.platforms.all-platform ? cnb_sha256)
      && !(mpcVersion.platforms.all-platform ? cnb_strip_prefix)
      && builtins.all (
        t:
        !(builtins.head t.versions).platforms.linux-x86_64 ? cnb_sha256
        && !(builtins.head t.versions).platforms.linux-x86_64 ? cnb_strip_prefix
      ) registry.tools
      && builtins.all (pkg: !(pkg ? cnb_sha256) && !(pkg ? cnb_strip_prefix)) pdkPlatform.packages
      && builtins.all (t: !((builtins.head t.versions).platforms.linux-x86_64 ? cnb_url)) (
        builtins.filter (
          t:
          !(builtins.elem t.name [
            "ecc"
            "ecc-placeopt"
            "ecc-sizer"
            "kepler-formal"
          ])
        ) registry.tools
      );
    packagesFollowRequires =
      map (pkg: pkg.path) pdkPlatform.packages == map (pkg: pkg.name) model.pdk.assets;
    mpcUpdateSource =
      mpcVersion.platforms.all-platform.update_source == {
        type = "github_branch";
        branch = "main";
      };
    requiresClosed =
      let
        ids = map (t: t.name) registry.tools ++ map (p: p.id) registry.pdks;
        deps = builtins.concatMap (t: builtins.concatMap (v: v.requires) t.versions) registry.tools;
      in
      builtins.all (dep: builtins.elem (lib.removePrefix "tool:" (lib.removePrefix "pdk:" dep)) ids) deps;
  };

  failedNegatives = builtins.filter (c: !c.ok) negativeCases;
  failedPositives = lib.filterAttrs (_: ok: !ok) registryChecks;

  negativeScript = lib.concatMapStrings (
    c:
    lib.optionalString (!c.ok) ''
      echo 'negative case should have failed: ${c.name}' >&2
      exit 1
    ''
  ) negativeCases;

  positiveScript = lib.concatStringsSep "\n" (
    lib.mapAttrsToList (name: _: ''
      echo 'registry projection check failed: ${name}' >&2
      exit 1
    '') failedPositives
  );

  jqScript = ''
    json="${registryJson}"
    test -s "$json"
    jq -e '.schema_version == 2' "$json"
    jq -e '(.tools | length) == 15 and (.pdks | length) == 1 and (.mpcs | length) == 2' "$json"
    jq -e 'all((.tools[] | select(.name != "ecc")), .mpcs[]; (.versions | length) == 1)' "$json"
    jq -e '[.tools[].name] | (index("ecc") and index("yosys") and index("kepler-formal") and index("ecc-placeopt") and index("ecc-sizer"))' "$json"
    jq -e '[.tools[].name] | sort == ["ecc", "ecc-fe", "ecc-fe-cpu-rtl", "ecc-fe-difftest-ref", "ecc-fe-examples", "ecc-fe-soc-ysyx-am", "ecc-placeopt", "ecc-sizer", "ecos-agent", "kepler-formal", "riscv-toolchain", "slang", "surfer", "verilator", "yosys"]' "$json"
    jq -e '[.tools[] | select(.name == "kepler-formal") | .category] == ["formal"]' "$json"
    jq -e '[.tools[] | select(.name == "ecos-agent")] | length == 1 and (.[0] |
      .category == "agent" and .versions[0].requires == ["tool:ecc", "tool:ecc-fe", "tool:slang", "tool:verilator"] and
      .versions[0].platforms["linux-x86_64"].strip_prefix == "ecos-agent")' "$json"
    jq -e '[.pdks[].id] == ["ics55"] and [.mpcs[].id] == ["mpc-frame", "mpc-user-kit"]' "$json"
    jq -e '(.pdks[0].versions | length == 1) and (.pdks[0].versions[0].version | test("^[a-f0-9]{40}$"))' "$json"
    jq -e '.pdks[0].versions[-1] | (has("requires") | not)' "$json"
    jq -e '.pdks[0].versions[-1].platforms["all-platform"] | (has("post_install") or has("supplemental_assets") | not)' "$json"
    jq -e '(.pdks[0].versions[-1].platforms["all-platform"].packages | length) == 7' "$json"
    jq -e 'all(.pdks[0].versions[-1].platforms["all-platform"].packages[]; has("path") and has("url") and has("cnb_url") and has("sha256") and has("size") and has("dest"))' "$json"
    jq -e '.pdks[0].versions[-1].platforms["all-platform"] | .url | contains("/v1/objects/sha256/")' "$json"
    jq -e '[.tools[] | select(.versions[0].platforms["linux-x86_64"] | has("cnb_url")) | .name] | sort == ["ecc", "ecc-placeopt", "ecc-sizer", "kepler-formal"]' "$json"
    jq -e 'all(.tools[] | select(.versions[0].platforms["linux-x86_64"] | has("cnb_url")) | .versions[0].platforms["linux-x86_64"].cnb_url; startswith("https://cnb.cool/"))' "$json"
    jq -e '[.tools[] | .versions[0].platforms["linux-x86_64"] | select(has("cnb_sha256"))] | length == 0' "$json"
    jq -e 'all(.pdks[0].versions[-1].platforms["all-platform"].packages[]; has("cnb_sha256") | not)' "$json"
    jq -e 'all(.mpcs[].versions[0].platforms["all-platform"]; (has("cnb_url") or has("cnb_sha256") or has("cnb_strip_prefix")) | not)' "$json"
    jq -e '.mpcs[0].versions[0].platforms["all-platform"].update_source == {"type": "github_branch", "branch": "main"}' "$json"
    jq -e '.mpcs[1].versions[0].platforms["all-platform"] | has("update_source") | not' "$json"
    jq -e '([.tools[] | select(.name == "yosys") | .versions[0].version] | length) == 1' "$json"
    jq -e '([.tools[].name] + [.pdks[].id]) as $ids
      | [.tools[].versions[].requires[]] as $deps
      | all($deps[]; . as $d | $ids | index($d | ltrimstr("tool:") | ltrimstr("pdk:")))' "$json"
    if grep -qE '"(post_install|supplemental_assets|sha256_url)"' "$json"; then
      echo 'retired registry field present' >&2
      exit 1
    fi
  '';
in
pkgs.runCommand "ecos-release-registry-render-check" { nativeBuildInputs = [ pkgs.jq ]; } ''
  set -euo pipefail
  ${negativeScript}
  ${positiveScript}
  ${jqScript}
  echo ok > "$out"
''
