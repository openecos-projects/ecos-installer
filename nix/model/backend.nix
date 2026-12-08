{ lib, semver }:

{ pins, rules }:

let
  inherit (import ../../lib { inherit lib; })
    checkFields
    requireNonEmpty
    requireHex
    requireHttpsUrl
    applyVersionMap
    interpolate
    ;

  names = [
    "ecc"
    "oss_cad_suite"
    "sizer"
    "kepler-formal"
  ];
  checked = checkFields "backend" names pins;

  component =
    name:
    let
      pin = checkFields "backend.${name}" [ "version" "sha256" ] (
        checked.${name} or (throw "missing backend pin: ${name}")
      );
      upstream = requireNonEmpty "backend.${name}.version" (pin.version or "");
      versionCheck =
        if name == "oss_cad_suite" then
          if builtins.match "[0-9]{4}-[0-9]{2}-[0-9]{2}" upstream == null then
            throw "backend.oss_cad_suite.version must be YYYY-MM-DD"
          else
            null
        else
          semver.parseTag upstream;
      rule = rules.${name};
      version = applyVersionMap "backend.${name}" (rule.version_map or null) upstream;
      urlFor =
        field:
        requireHttpsUrl "backend.${name}.${field}" (
          interpolate "backend.${name}.${field}" rule.${field} upstream version
        );
      url = urlFor "url_template";
    in
    builtins.deepSeq versionCheck {
      inherit version url;
      name = builtins.baseNameOf url;
      sha256 = requireHex "backend.${name}" (pin.sha256 or "");
      cnbUrl = if rule ? cnb_url_template then urlFor "cnb_url_template" else "";
    };

  model = {
    ecc = (component "ecc") // {
      tag = checked.ecc.version;
    };
    ossCadSuite = component "oss_cad_suite";
    sizer = (component "sizer") // {
      cnbSha256 = "";
    };
    toolsByName.kepler-formal = component "kepler-formal";
  };
in
builtins.deepSeq model model
