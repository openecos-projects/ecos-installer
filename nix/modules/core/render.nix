# Render the installer, registry, and runner manifest from the merged model.
{ self, ... }:

{
  perSystem =
    {
      config,
      pkgs,
      lib,
      ...
    }:
    let
      ecos = config.ecos;
      model = ecos.model;

      # ---- installer render (formerly nix/release/installer.nix) ----
      declared = builtins.fromTOML (builtins.readFile ./placeholders.toml);

      assetRow =
        a:
        lib.concatStringsSep "\t" [
          a.name
          a.sha256
          a.url
          (if a.cnbUrl == "" then "-" else a.cnbUrl)
          a.dest
        ];

      formats = {
        raw = v: v;
        int = toString;
        basename = builtins.baseNameOf;
        lines = lib.concatStringsSep "\n";
        assetTable = assets: lib.concatMapStringsSep "\n" assetRow assets;
      };

      renderValue =
        name: spec:
        let
          format = spec.format or "raw";
        in
        if builtins.hasAttr format formats then
          formats.${format} (lib.getAttrFromPath (lib.splitString "." spec.path) model)
        else
          throw "unknown format for placeholder ${name}: ${format}";

      mapping =
        lib.mapAttrs' (name: spec: lib.nameValuePair "@${name}@" (renderValue name spec)) declared
        // {
          "@LEGACY_OSS_LOCK@" = builtins.readFile ../../tools/legacy-oss.toml;
        };

      from = builtins.attrNames mapping;
      to = builtins.attrValues mapping;
      rendered = builtins.replaceStrings (from ++ [ "@INSTALLER_REVISION@" ]) (
        to ++ [ (toString self.lastModified) ]
      ) ecos.template;
      leftover = builtins.filter (k: lib.hasInfix k rendered) from;
      leftoverAny = builtins.any (line: builtins.match ".*@[A-Z][A-Z0-9_]*@.*" line != null) (
        lib.splitString "\n" rendered
      );
      unix = builtins.replaceStrings [ "\r\n" ] [ "\n" ] rendered;

      generated =
        if leftover != [ ] then
          throw "unsubstituted installer placeholders: ${lib.concatStringsSep ", " leftover}"
        else if leftoverAny then
          throw "unsubstituted installer placeholder remains"
        else if lib.hasSuffix "\n" unix then
          unix
        else
          unix + "\n";

      # ---- registry projection (formerly nix/release/registry.nix) ----
      optionalStringField = value: name: lib.optionalAttrs (value != "") { ${name} = value; };

      platformEntry =
        tool:
        {
          url = tool.url;
          sha256 = tool.sha256;
          size = tool.size;
        }
        // optionalStringField tool.cnbUrl "cnb_url"
        // optionalStringField tool.metadataUrl "metadata_url"
        // optionalStringField tool.stripPrefix "strip_prefix";

      supportedEcc = builtins.fromJSON (builtins.readFile ./ecc-supported.json);
      # The current lock can still point at a supported, pre-PlaceOpt release.
      # Preserve its published dependencies until the ECC lock advances.
      pinnedEcc = lib.findFirst (v: v.version == model.ecc.version) model.ecc.tool supportedEcc;
      toolEntity = tool: {
        name = tool.name;
        display_name = tool.displayName;
        description = tool.description;
        category = tool.category;
        homepage = tool.homepage;
        versions = [
          {
            version = tool.version;
            platforms.${tool.platform} = platformEntry tool;
            requires = tool.requires;
          }
        ]
        ++ lib.optionals (tool.name == "ecc") (builtins.filter (v: v.version != tool.version) supportedEcc);
      };

      # CLI and Studio identify the same PDK by its complete upstream commit.
      pdkEntity =
        let
          pdk = model.pdk;
        in
        {
          id = pdk.id;
          display_name = pdk.displayName;
          description = pdk.description;
          category = pdk.category;
          homepage = pdk.homepage;
          versions = [
            {
              version = pdk.version;
              platforms.all-platform = {
                url = pdk.base.url;
                sha256 = pdk.base.sha256;
                size = pdk.base.size;
                strip_prefix = pdk.base.stripPrefix;
              }
              // optionalStringField pdk.base.cnbUrl "cnb_url"
              // optionalStringField pdk.base.cnbSha256 "cnb_sha256"
              // lib.optionalAttrs (pdk.base ? cnbStripPrefix) {
                cnb_strip_prefix = pdk.base.cnbStripPrefix;
              }
              // {
                packages = map (pkg: {
                  path = pkg.name;
                  url = pkg.url;
                  cnb_url = pkg.cnbUrl;
                  sha256 = pkg.sha256;
                  size = pkg.size;
                  dest = pkg.dest;
                }) pdk.assets;
              };
            }
          ];
        };

      mpcEntity = mpc: {
        id = mpc.id;
        display_name = mpc.displayName;
        description = mpc.description;
        category = mpc.category;
        homepage = mpc.homepage;
        versions = [
          {
            version = mpc.version;
            platforms.${mpc.platform} = {
              url = mpc.url;
              sha256 = mpc.sha256;
              size = mpc.size;
              strip_prefix = mpc.stripPrefix;
            }
            // lib.optionalAttrs (mpc.updateSource != null) {
              update_source = mpc.updateSource;
            };
          }
        ];
      };

      tools = builtins.sort (a: b: a.name < b.name) (
        map toolEntity (
          [
            {
              name = "ecc-sizer";
              displayName = "ECC Sizer";
              description = "Portable preplacement and timing optimization runtime.";
              category = "backend";
              homepage = "https://github.com/${model.sizer.githubRepo}";
              requires = [ ];
              inherit (model.sizer)
                version
                url
                cnbUrl
                sha256
                size
                stripPrefix
                ;
              platform = "linux-x86_64";
              metadataUrl = "";
            }
            {
              name = model.ecc.tool.name;
              displayName = model.ecc.tool.displayName;
              description = model.ecc.tool.description;
              category = model.ecc.tool.category;
              homepage = model.ecc.tool.homepage;
              requires = pinnedEcc.requires;
              version = model.ecc.version;
              platform = "linux-x86_64";
              url = model.ecc.url;
              cnbUrl = model.ecc.cnbUrl;
              sha256 = model.ecc.sha256;
              size = model.ecc.size;
              metadataUrl = "";
              stripPrefix = "";
            }
            {
              name = model.ossCadSuite.tool.name;
              displayName = model.ossCadSuite.tool.displayName;
              description = model.ossCadSuite.tool.description;
              category = model.ossCadSuite.tool.category;
              homepage = model.ossCadSuite.tool.homepage;
              requires = model.ossCadSuite.tool.requires;
              version = model.ossCadSuite.version;
              platform = "linux-x86_64";
              url = model.ossCadSuite.url;
              # The upstream CNB repository is missing locked dates.
              # Use the verified OSS copy in the public registry.
              cnbUrl = "";
              sha256 = model.ossCadSuite.sha256;
              size = model.ossCadSuite.size;
              metadataUrl = "";
              stripPrefix = model.ossCadSuite.stripPrefix;
            }
          ]
          ++ model.tools
        )
      );

      freezeTool =
        tool:
        lib.hasPrefix "ecc-fe" tool.name
        || builtins.elem tool.name [
          "ecos-agent"
          "riscv-toolchain"
          "slang"
          "verilator"
          "surfer"
          "yosys"
        ];
      assetKey = asset: "v1/objects/sha256/${asset.sha256}/${builtins.baseNameOf asset.url}";
      frontendAssets =
        map
          (tool: {
            inherit (tool) url sha256 size;
            key = assetKey tool;
          })
          (
            [
              model.pdk.base
              model.ossCadSuite
            ]
            ++ builtins.filter freezeTool model.tools
          );
      freezeEntity =
        entity:
        if !(freezeTool entity) then
          entity
        else
          let
            freeze =
              v:
              v
              // {
                platforms = lib.mapAttrs (
                  _: asset:
                  (removeAttrs asset [ "metadata_url" ])
                  // {
                    url = "https://release.openecos.com/${assetKey asset}";
                  }
                ) v.platforms;
              };
          in
          entity // { versions = map freeze entity.versions; };
      # Retain the original GitHub archive as a byte-identical fallback to
      # the public OSS copy. Both sources share the digest and archive prefix.
      frozenPdk = pdkEntity // {
        versions = map (
          v:
          v
          // {
            platforms.all-platform =
              (removeAttrs v.platforms.all-platform [
                "cnb_url"
                "cnb_sha256"
                "cnb_strip_prefix"
              ])
              // {
                url = "https://release.openecos.com/${assetKey model.pdk.base}";
                mirrors = [ { inherit (model.pdk.base) url; } ];
              };
          }
        ) pdkEntity.versions;
      };
      registry = (builtins.fromJSON (builtins.readFile ./profiles.json)) // {
        channels = {
          default = "alpha";
          stable = "alpha";
          nightly = "nightly";
        };
        upstream_pdk_profile = "ics55-9t-full";
        schema_version = 2;
        tools = map freezeEntity tools;
        pdks = [ frozenPdk ];
        mpcs = map mpcEntity (builtins.sort (a: b: a.id < b.id) model.mpcs);
      };
      runnerAsset =
        assetName: asset:
        {
          asset_name = assetName;
          inherit (asset) url sha256 size;
        }
        // optionalStringField (asset.cnbUrl or "") "cnb_url"
        // optionalStringField (asset.stripPrefix or "") "strip_prefix";

      runnerComponent =
        assetName: component: runnerAsset assetName component // { inherit (component) version; };
      manifestTool =
        name:
        let
          tool = model.toolsByName.${name};
        in
        runnerComponent tool.assetName tool;
      runnerComponents = {
        ecc = runnerComponent model.ecc.name model.ecc // {
          inherit (model.ecc) tag;
        };
        oss-cad-suite = runnerComponent model.ossCadSuite.name model.ossCadSuite;
        ecc-placeopt = manifestTool "ecc-placeopt";
        ecc-sizer = runnerComponent model.sizer.name model.sizer;
        kepler-formal = manifestTool "kepler-formal";
      };

      pdk = model.pdk;
      pdkAsset = pkg: runnerAsset pkg.name pkg // { inherit (pkg) id kind; };

      mpcContracts = {
        mpc-frame = "legacy_spec_v0";
        mpc-user-kit = "mpc66_v1";
      };

      # Gate each published projection, including builds that skip flake checks.
      kit = model.mpcsById.mpc-user-kit;
      kitArchive = pkgs.fetchurl { inherit (kit) url sha256; };
      writeMpcJson =
        name: text:
        pkgs.writeTextFile {
          inherit name text;
          checkPhase = ''
            ${pkgs.python3}/bin/python3 ${../../tools/mpc-kit-check.py} \
              ${../../_sources/generated.json} --archive ${kitArchive}
          '';
        };

      runnerManifest = {
        schema_version = 1;
        platform = {
          inherit (model.platform) os cpu;
          min_glibc = with model.platform.minGlibc; "${toString major}.${toString minor}";
        };
        toolchain_versions = {
          ecc = runnerComponents.ecc.version;
          ossCadSuite = runnerComponents.oss-cad-suite.version;
          eccPlaceopt = runnerComponents.ecc-placeopt.version;
          eccSizer = runnerComponents.ecc-sizer.version;
          keplerFormal = runnerComponents.kepler-formal.version;
        };
        runner_components = runnerComponents;
        fastcheck_tools = lib.genAttrs [ "slang" "verilator" ] manifestTool;
        pdk = {
          inherit (pdk) id name;
          # The web runner identifies the 9T release independently of its pinned archive commit.
          version = "2.0.0";
          tag = "v2.0.0";
          tech_lef = pdk.techLef;
          cell_lefs = pdk.cellLefs;
          liberty_files = pdk.libertyFiles;
          base =
            pdkAsset pdk.base
            // optionalStringField pdk.base.cnbSha256 "cnb_sha256"
            // lib.optionalAttrs (pdk.base ? cnbStripPrefix) {
              cnb_strip_prefix = pdk.base.cnbStripPrefix;
            };
          packages = map (pkg: pdkAsset pkg // { inherit (pkg) dest; }) pdk.assets;
        };
        mpcs = lib.mapAttrs (id: mpc: {
          inherit id;
          inherit (mpc)
            version
            url
            sha256
            size
            platform
            ;
          display_name = mpc.displayName;
          strip_prefix = mpc.stripPrefix;
          contract_version = mpcContracts.${id};
        }) model.mpcsById;
      };
    in
    {
      ecos = {
        inherit generated registry runnerManifest;
        runnerManifestFile = writeMpcJson "runner-manifest.json" (builtins.toJSON runnerManifest + "\n");
        upstreamRegistry = writeMpcJson "upstream-registry.json" (
          builtins.toJSON (
            registry
            // {
              inherit tools;
              pdks = [ pdkEntity ];
            }
          )
        );
        frontendAssets = pkgs.writeText "frontend-assets.json" (builtins.toJSON frontendAssets);
        eccInstaller = pkgs.writeTextFile {
          name = "ecc-installer.sh";
          executable = true;
          text = generated;
          checkPhase = ''
            ${pkgs.dash}/bin/dash -n "$target"
            ${pkgs.bash}/bin/bash -n "$target"
          '';
        };
        # Pretty-printed (2-space indent, trailing newline) so the legacy
        # sync PRs produce reviewable line-based diffs; consumers parse JSON
        # and are whitespace-agnostic.
        toolRegistry = pkgs.runCommand "tool-registry.json" { nativeBuildInputs = [ pkgs.jq ]; } ''
          jq . ${writeMpcJson "tool-registry-compact.json" (builtins.toJSON registry)} > $out
        '';
      };
    };
}
