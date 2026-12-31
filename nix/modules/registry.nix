# Registry domain: the tool-registry.json package, URL reachability, and
# the registry projection checks.
{ ... }:

{
  perSystem =
    {
      config,
      pkgs,
      lib,
      libs,
      ...
    }:
    let
      ecos = config.ecos;
      semver = libs.semver;
      loadModel = import ../model/model.nix { inherit lib semver; };

      checkRegistryUrls = pkgs.writeShellApplication {
        name = "check-registry-urls";
        runtimeInputs = [ pkgs.python3 ];
        text = ''
          exec python3 ${../tools/registry-url-checker.py} "$@"
        '';
      };

      publishRegistryR2 = pkgs.writeShellApplication {
        name = "publish-registry-r2";
        runtimeInputs = [
          pkgs.jq
          pkgs.curl
          pkgs.python3
          pkgs.coreutils
          pkgs.diffutils
          pkgs.gnused
        ];
        text = ''
          export FRONTEND_ASSETS=${ecos.frontendAssets}
          export TOOL_REGISTRY=${lib.escapeShellArg (toString ecos.toolRegistry)}
          ${builtins.readFile ../scripts/r2-lib.sh}
          ${builtins.readFile ../scripts/publish-registry-r2.sh}
        '';
      };
    in
    {
      packages.upstream-registry = ecos.upstreamRegistry;
      packages.tool-registry = ecos.toolRegistry;

      apps = {
        check-registry-urls = {
          type = "app";
          program = "${checkRegistryUrls}/bin/check-registry-urls";
        };
        publish-registry-r2 = {
          type = "app";
          program = "${publishRegistryR2}/bin/publish-registry-r2";
        };
        # Keep the pre-migration CLI name working.
        publish-registry-oss = {
          type = "app";
          program = "${publishRegistryR2}/bin/publish-registry-r2";
        };
      };

      checks = {
        registry-render = import ../tests/registry-render.nix {
          inherit
            lib
            pkgs
            loadModel
            ;
          inherit (ecos) toolchain locks;
          registry = ecos.registry;
          registryJson = ecos.toolRegistry;
        };
        registry-publication =
          pkgs.runCommand "registry-publication"
            {
              nativeBuildInputs = [
                pkgs.python3
                pkgs.bash
                pkgs.jq
                pkgs.curl
              ];
            }
            ''
              python3 ${../tests/publish-registry.py} ${../scripts/publish-registry-r2.sh} ${../scripts/r2-lib.sh}
              touch "$out"
            '';
        registry-url-tests =
          pkgs.runCommand "ecos-release-registry-url-tests"
            {
              nativeBuildInputs = [ pkgs.python3 ];
            }
            ''
              REGISTRY_URL_CHECKER=${../tools/registry-url-checker.py} \
                python3 ${../tests/test-registry-url-checker.py}
              echo ok > "$out"
            '';
      };
    };
}
