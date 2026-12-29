# Shared computed layer: the single-source-of-truth values every domain
# module consumes (rules/locks merged model, rendered installer text,
# registry and runner manifest attrsets, and their published artifacts).
#
# Everything is an option so domain modules compose through config.ecos.*
# instead of sharing a flake-wide let.
{ flake-parts-lib, lib, ... }:

let
  inherit (flake-parts-lib) mkPerSystemOption;
in
{
  options.perSystem = mkPerSystemOption {
    _file = ./shared.nix;
    options.ecos = {
      templatePath = lib.mkOption { type = lib.types.path; };
      template = lib.mkOption { type = lib.types.str; };
      toolchain = lib.mkOption { type = lib.types.raw; };
      locks = lib.mkOption { type = lib.types.raw; };
      model = lib.mkOption { type = lib.types.raw; };
      generated = lib.mkOption { type = lib.types.str; };
      registry = lib.mkOption { type = lib.types.raw; };
      runnerManifest = lib.mkOption { type = lib.types.raw; };
      runnerManifestFile = lib.mkOption { type = lib.types.package; };
      eccInstaller = lib.mkOption { type = lib.types.package; };
      upstreamRegistry = lib.mkOption { type = lib.types.package; };
      frontendAssets = lib.mkOption { type = lib.types.package; };
      toolRegistry = lib.mkOption { type = lib.types.package; };
    };
  };

  config.perSystem =
    { pkgs, lib, ... }:
    let
      libs = import ../../../lib { inherit lib; };
      semver = libs.semver;
      loadModel = import ../../model/model.nix { inherit lib semver; };

      templatePath = ../../../templates/ecc-installer.sh.in;
      toolchain = builtins.fromTOML (builtins.readFile ../../toolchain.toml);
      locks = builtins.fromJSON (builtins.readFile ../../_sources/generated.json);
      model = loadModel {
        rules = toolchain;
        inherit locks;
      };
    in
    {
      # Make the repo library available as a module argument everywhere,
      # instead of each domain module re-importing ../../../lib.
      _module.args.libs = libs;

      ecos = {
        inherit
          templatePath
          toolchain
          locks
          model
          ;
        template = builtins.readFile templatePath;
        # The remaining options are computed by core/render.nix.
      };
    };
}
