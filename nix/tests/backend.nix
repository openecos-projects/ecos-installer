{
  lib,
  pkgs,
  semver,
  rules,
  text,
}:

let
  load = import ../model/backend.nix { inherit lib semver; };
  pins = builtins.fromTOML (builtins.readFile ../backend.toml);
  model = load { inherit pins rules; };
  changed = load {
    inherit rules;
    pins = pins // {
      ecc = pins.ecc // {
        version = "v9.0.1";
      };
      oss_cad_suite = pins.oss_cad_suite // {
        version = "2026-01-01";
      };
      sizer = pins.sizer // {
        version = "v9.0.2";
      };
      kepler-formal = pins.kepler-formal // {
        version = "v9.0.3";
      };
    };
  };
  rejected =
    bad:
    !(builtins.tryEval (load {
      inherit rules;
      pins = bad;
    })).success;
in
assert changed.ecc.tag == "v9.0.1";
assert lib.hasInfix "/v9.0.1/" changed.ecc.url;
assert changed.ossCadSuite.version == "20260101";
assert lib.hasSuffix "/2026-01-01/oss-cad-suite-linux-x64-20260101.tgz" changed.ossCadSuite.url;
assert changed.sizer.name == "ecc-sizer-9.0.2-linux-x64.tar.gz";
assert lib.hasInfix "/v9.0.2/" changed.sizer.cnbUrl;
assert lib.hasInfix "/v9.0.3/" changed.toolsByName.kepler-formal.url;
assert changed.ecc.sha256 == pins.ecc.sha256;
assert rejected (builtins.removeAttrs pins [ "ecc" ]);
assert rejected (
  pins
  // {
    pdk = {
      version = "v1.10.102";
    };
  }
);
assert rejected (
  pins
  // {
    ecc = pins.ecc // {
      version = "../bad";
    };
  }
);
assert rejected (
  pins
  // {
    sizer = pins.sizer // {
      sha256 = "invalid";
    };
  }
);
assert rejected (
  pins
  // {
    ecc = pins.ecc // {
      typo = "value";
    };
  }
);
assert rejected (
  pins
  // {
    oss_cad_suite = pins.oss_cad_suite // {
      version = "latest";
    };
  }
);
assert lib.hasInfix "ECC_TAG=${lib.escapeShellArg model.ecc.tag}" text;
assert lib.hasInfix "ECC_SHA256=${lib.escapeShellArg model.ecc.sha256}" text;
assert lib.hasInfix "SIZER_URL=${lib.escapeShellArg model.sizer.url}" text;
assert lib.hasInfix "OSS_CAD_VERSION=${lib.escapeShellArg model.ossCadSuite.version}" text;
assert lib.hasInfix "KEPLER_URL=${lib.escapeShellArg model.toolsByName.kepler-formal.url}" text;
pkgs.runCommand "ecos-release-backend-check" { } ''
  echo ok > "$out"
''
