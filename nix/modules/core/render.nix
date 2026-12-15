# Render layer: turn the merged model into the two published artifacts
# (the installer text and the registry attrset). Absorbs the former
# nix/release/{installer,registry}.nix functions; with everything inside
# the module system, lib comes from the module arguments.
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
                # The CNB base archive is a git archive with different bytes
                # from the GitHub tarball, so it carries its own cnb_sha256.
                cnb_url = pdk.base.cnbUrl;
                cnb_sha256 = pdk.base.cnbSha256;
                sha256 = pdk.base.sha256;
                size = pdk.base.size;
                strip_prefix = pdk.base.stripPrefix;
              }
              # The CNB git archive also lacks the GitHub wrapper directory,
              # so the mirror extracts with its own (empty) strip prefix.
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

      mpcEntity =
        let
          mpc = model.mpc;
        in
        {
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
                update_source = {
                  type = mpc.updateSource.type;
                  branch = mpc.updateSource.branch;
                };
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
              requires = model.ecc.tool.requires;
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
      # The legacy CNB git archive is an upstream-only override. The public
      # registry uses the exact GitHub archive frozen and read back from OSS.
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
        mpcs = [ mpcEntity ];
      };
    in
    {
      ecos = {
        inherit generated registry;
        upstreamRegistry = pkgs.writeText "upstream-registry.json" (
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
          jq . ${pkgs.writeText "tool-registry-compact.json" (builtins.toJSON registry)} > $out
        '';
      };
    };
}
