{ pkgs, runnerManifestFile }:

pkgs.runCommand "ecos-runner-manifest-render-check" { nativeBuildInputs = [ pkgs.jq ]; } ''
  set -euo pipefail
  json="${runnerManifestFile}"

  jq -e '
    keys == ["fastcheck_tools", "mpcs", "pdk", "platform", "runner_components", "schema_version", "toolchain_versions"] and
    .schema_version == 1 and
    .platform == {os: "linux", cpu: "x86_64", min_glibc: "2.34"} and
    (.runner_components | keys) == ["ecc", "ecc-placeopt", "ecc-sizer", "kepler-formal", "oss-cad-suite"] and
    .toolchain_versions == (.runner_components | {
      ecc: .ecc.version,
      ossCadSuite: .["oss-cad-suite"].version,
      eccPlaceopt: .["ecc-placeopt"].version,
      eccSizer: .["ecc-sizer"].version,
      keplerFormal: .["kepler-formal"].version
    })
  ' "$json"

  jq -e '
    def archive:
      (.sha256 | test("^[0-9a-f]{64}$")) and
      (.size | type == "number" and . > 0 and floor == .) and
      (.url | startswith("https://")) and
      (.url | split("/") | last) == .asset_name and
      (if has("cnb_url") then (.cnb_url | startswith("https://cnb.cool/")) else true end) and
      (if has("strip_prefix") then (.strip_prefix | type == "string" and length > 0) else true end);
    def tool: archive and (.version | test("^[A-Za-z0-9][A-Za-z0-9_.+-]*$"));
    all(.runner_components[], .fastcheck_tools[]; tool) and
    (.runner_components |
      (.ecc | .tag == "v\(.version)" and .asset_name == "ecc-cli-linux-x86_64.tar.gz") and
      (.["oss-cad-suite"] | .asset_name == "oss-cad-suite-linux-x64-\(.version).tgz" and
        .strip_prefix == "oss-cad-suite") and
      (.["ecc-placeopt"] | .asset_name as $placeopt | .strip_prefix == "ecc-placeopt-v\(.version)-linux-x86_64-cpu" and
        .asset_name == "\(.strip_prefix).tar.gz" and (.cnb_url | endswith("/" + $placeopt))) and
      (.["ecc-sizer"] | .strip_prefix == "ecc-sizer-\(.version)" and .asset_name == "ecc-sizer-\(.version)-linux-x64.tar.gz") and
      (.["kepler-formal"] | .strip_prefix == "kepler-formal-\(.version)-linux-x86_64" and
        .asset_name == "\(.strip_prefix).tar.gz")) and
    (.fastcheck_tools | keys) == ["slang", "verilator"]
  ' "$json"

  jq -e '
    def cell($flavor): "ICsprout55_SC9T_BASIC_\($flavor)";
    def pdk_archive:
      (.sha256 | test("^[0-9a-f]{64}$")) and
      (.size | type == "number" and . > 0 and floor == .) and
      (.url | startswith("https://github.com/openecos-projects/icsprout55-pdk/"));
    ["HVT", "LVT", "SVT"] as $flavors |
    .pdk |
    .id == "ics55" and .name == "icsprout55" and .version == "2.0.0" and .tag == "v2.0.0" and
    .tech_lef == "prtech/techLEF/N551P6M_ecos.lef" and
    .cell_lefs == [$flavors[] | "IP/STD_cell/\(cell(.))/lef/ICsprout55_9T\(.)_basic.lef"] and
    .liberty_files == [$flavors[] | "IP/STD_cell/\(cell(.))/liberty/ICsprout55_9T\(.)_tt_v1p2_25c_basic_nldm.lib"] and
    (.base |
      (.url | split("/") | last | rtrimstr(".tar.gz")) as $commit |
      pdk_archive and .id == "icsprout55-base" and .kind == "base" and
      ($commit | test("^[0-9a-f]{40}$")) and
      .url == "https://github.com/openecos-projects/icsprout55-pdk/archive/\($commit).tar.gz" and
      .strip_prefix == "icsprout55-pdk-\($commit)" and .asset_name == "\(.strip_prefix).tar.gz" and
      (has("cnb_url") or has("cnb_sha256") or has("cnb_strip_prefix") | not)) and
    ([.packages[].id] | sort) ==
      (([$flavors[] | "\(cell(.))_liberty_nldm"] +
        [$flavors[] | "\(cell(.))_gds"] + ["ICsprout_55LLULP1225_IO_0901_gds"]) | sort) and
    all(.packages[]; pdk_archive and .asset_name == "\(.id).tar.bz2" and
      (.url | contains("/releases/download/v2-")) and
      (.cnb_url | startswith("https://cnb.cool/ecoslab/icsprout55-pdk/-/releases/download/v2-")) and
      (.url | split("/") | last) == .asset_name and (.cnb_url | split("/") | last) == .asset_name and
      if .id == "ICsprout_55LLULP1225_IO_0901_gds" then .kind == "gds" and .dest == "IP/IO"
      elif .id | endswith("_liberty_nldm") then .kind == "liberty" and .dest == "IP/STD_cell/\(.id | rtrimstr("_liberty_nldm"))"
      else .kind == "gds" and .dest == "IP/STD_cell/\(.id | rtrimstr("_gds"))"
      end)
  ' "$json"

  jq -e '
    .mpcs |
    keys == ["mpc-frame", "mpc-user-kit"] and
    (to_entries | all(.[];
      .key == .value.id and
      (.value | .platform == "all-platform" and
        (.size | type == "number" and . > 0 and floor == .) and
        (.version | test("^[A-Za-z0-9][A-Za-z0-9_.+-]*$")) and
        (.display_name | type == "string" and length > 0) and
        .strip_prefix == "\(.id)-\(.url | split("/") | last | rtrimstr(".tar.gz"))" and
        (.sha256 | test("^[0-9a-f]{64}$")) and
        (.url | startswith("https://github.com/openecos-projects/"))))) and
    (.["mpc-frame"] | .contract_version == "legacy_spec_v0") and
    (.["mpc-user-kit"] |
      .contract_version == "mpc66_v1" and (.version | test("^[0-9a-f]{40}$")) and
      .strip_prefix == "mpc-user-kit-\(.version)" and
      .url == "https://github.com/openecos-projects/mpc-user-kit/archive/\(.version).tar.gz")
  ' "$json"

  echo ok > "$out"
''
