{ ... }:

{
  perSystem =
    { config, pkgs, ... }:
    let
      ecos = config.ecos;
    in
    {
      packages.runner-manifest = ecos.runnerManifestFile;
      checks.runner-manifest-render = import ../tests/runner-manifest-render.nix {
        inherit pkgs;
        inherit (ecos) runnerManifestFile;
      };
    };
}
