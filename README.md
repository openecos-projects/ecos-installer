# ECOS installer

ECOS is in **Alpha testing** on Linux x86_64 (ECC requires glibc ≥ 2.34). The ECC CLI and ECOS Studio use [ecosup](ecosup/README.md), the Rust installer for signed toolchain snapshots. End users do not need Nix. The v1 installer service supports the ICS55 main PDK (`ics55-v2`, 9T) only. Public installation requires a release build with production trust keys, published bootstrap files and a signed snapshot whose ECC runtime reports this schema.

The published ECC `v0.1.0-alpha.12` binary cannot activate a 9T snapshot. Check `ecc version --json` for `pdk_schema` set to `ics55-v2` and `ics55-9t-standard` in `supported_pdk_profiles` when selecting a build.

## Install ECC

**Do not run the public `latest/ecc-installer.sh` script for ICS55 9T.** The copy checked on 2026-12-23 installs an obsolete PDK directly. Obtain a trusted release of `ecosup` from your deployment administrator and verify its signature or SHA-256 through an independent channel. Use a service that has published a signed 9T snapshot. If none is available, stop before installation.

The following commands use `jq` to select the standard 9T profile and pin the exact snapshot resolved by `ecosup`. If you use a private mirror or Nightly, pass the same `--mirror` and `--channel` options to both `resolve` and `install`.

```sh
(
  set -eu
  plan=$(ecosup --json resolve --profile cli --with-toolchain --pdk-profile standard)
  digest=$(printf '%s\n' "$plan" | jq -er '
    select(.event == "plan" and .pdk_profile == "ics55-9t-standard" and .disk_ok)
    | .snapshot_digest')
  ecosup install --profile cli --with-toolchain --pdk-profile standard --expected-snapshot "$digest"
  ecosup exec --profile cli -- ecc version --json
  ecosup exec --profile cli -- ecc pdk verify --profile standard --json
  ecosup doctor --verify-integrity
)
```

Direct installation activates the CLI profile. Run `ecosup exec --profile cli -- ecc <args>` to use that profile even if an older `ecc` is on your PATH. For a shorthand in a POSIX shell, define the following function in your session.

```sh
ecc() { ecosup exec --profile cli -- ecc "$@"; }
```

The default installation includes ECC, Yosys, ECC Sizer, Kepler Formal and the **standard ICS55 9T** PDK. `--ecc-only` selects a minimal install. Upgrades carry forward the selected suite and PDK tier. Use `--with-toolchain` to expand a minimal installation. The plan reports download, reuse and peak disk bytes, available space and destination. Allow at least 6 GiB for standard and 15 GiB for full on a cold install. The estimate grows with archive sizes and copy requirements.

A fresh CLI install uses `backend_default` and skips Agent and frontend tools. Use the same options for `resolve`, `fetch` and `install`.

- `ecosup install --with-agent` selects `studio_agent`, adding ECOS Agent, ECC FE, Slang and Verilator (about 44 MiB). Run `ecosup exec -- ecos-agent probe --json` to check backend and frontend availability.
- `--with-cpu-sim` independently adds `frontend_cpu_sim` (about 537 MiB), including the RISC-V toolchain. Combine both flags for Agent with CPU simulation.

## Choose a region or work offline

| Option | Signed control files | Component data |
| --- | --- | --- |
| `--mirror cn` | Aliyun OSS/CDN | CNB Release, then OSS/CDN. GitHub redirects are blocked. |
| `--mirror global` | GitHub Pages, then OSS/CDN | GitHub Releases, then OSS/CDN |
| `--mirror auto` | Regional defaults and signed fallback policy | Remembers recent successes and failure cooldowns |
| `--mirror https://mirror.example.org` | Private static v1 site | Same origin, content-addressed objects |
| `--offline` | Locally verified metadata | Verified local objects, trees and seeds only |

No Cloudflare account or GitHub API token is needed. A signed `v1/mirrors.json` can add endpoints and change priority without a new client. Use the same profile options when preparing and consuming an offline installation.

```sh
ecosup fetch --mirror cn --pdk-profile lite
ecosup install --offline --pdk-profile lite
ecosup exec --offline --profile cli -- ecc pdk verify --profile lite
```

A new offline install needs a current signed channel and its exact snapshot. Running an already installed snapshot is independent of channel freshness. For a completely disconnected shell use the installed binary directly.

## ICS55 9T tiers

| CLI selection | Contents |
| --- | --- |
| `--pdk-profile lite` | Base, GDS, 9 NLDM files across MAX/TYP/MIN |
| `--pdk-profile standard` | Adds WCL and ML for all five PVT corners in the 13 default STA scenarios, 15 NLDM files |
| `--pdk-profile full` | Adds 33 extended files for 48 NLDM files across 16 corners |
| `pdk add ccs` | Optional CCS overlay on any NLDM selection |

Run `ecosup resolve --pdk-profile standard` with the desired tier to see download sizes for the selected snapshot and local cache.

```sh
ecosup pdk status
ecosup pdk add standard
ecosup pdk add extra
ecosup pdk add ccs --corner ss
ecosup pdk import /opt/eda/ics55 --shared-readonly
ecosup install --shared-pdk /opt/eda/ics55
```

### Reuse an existing local PDK without re-downloading

If you already have a verified `ics55-v2` checkout on disk (for example a `git clone` with its required release `.lib`/`.gds` archives extracted, or a team NFS mirror), you do not need to re-download the managed PDK archives or reserve the 6–15 GiB cold-install managed PDK disk space:

```sh
# Option 1: bind directly on install
ecosup install --shared-pdk /opt/eda/ics55

# Option 2: register once, then run plain install (0 B PDK download, no 6 GiB cold PDK floor)
ecosup pdk import /opt/eda/ics55
ecosup install

# Option 3: automatic reuse from ECC_PDK_ROOT (or CHIPCOMPILER_ICS55_PDK_ROOT) on fresh install
ECC_PDK_ROOT=/opt/eda/ics55 ecosup install

# Override auto-reuse or switch an external binding to a managed PDK download
ecosup install --managed-pdk
ecosup install --pdk-profile standard --managed-pdk
```

PDK resolution order when `--ecc-only` is not set:

1. `--shared-pdk <dir>`: fail-closed external read-only mount (`pdk_source: "flag"`).
2. `--managed-pdk`: force managed PDK view (`pdk_source: "managed"`, mutually exclusive with `--shared-pdk` and `--ecc-only`).
3. Active profile binding: upgrades preserve an existing external PDK binding (`pdk_source: "active"`). Passing `--pdk-profile` on an active external binding without `--managed-pdk` fails safely instead of silently downloading a managed PDK.
4. Fresh install without `--pdk-profile` / `--managed-pdk`: reuses the latest valid external PDK from `state/installations/registry.json` (`pdk import` or the sibling `cli`/`studio` active profile under the same `ECOS_HOME`, `pdk_source: "registry"`), then checks `ECC_PDK_ROOT` → `CHIPCOMPILER_ICS55_PDK_ROOT` (`pdk_source: "env"`, disable with `ECOSUP_IGNORE_ENV_PDK=1`). Invalid or legacy environment paths emit a warning and fall back to managed `standard`.
5. Default fallback: managed `ics55-9t-standard` (`pdk_source: "managed"`).

The `plan` event includes `pdk_ownership`, `pdk_root`, and `pdk_source` so you can verify PDK reuse before downloading, and external PDK installs only require disk space for the tools actually downloaded/extracted (skipping the 6 GiB / 15 GiB managed PDK cold floor). Top-level `.git` metadata in an external `git clone` checkout is skipped during layout scanning while keeping all `VERSION` and SHA-256 manifest checks strictly enforced.

`extra` completes the full NLDM set. Additions use the active snapshot and keep existing layers. Older snapshots with the seven upstream GDS/NLDM packages map to full. Managed, imported and shared PDKs must contain `VERSION` set to `ics55-v2`. The installer checks standard-cell Liberty and GDS supplements against `sha256/release-files.sha256` (NLDM/GDS) and `sha256/release-ccs-lib-files.sha256` (CCS, required when CCS files are present). IO Liberty and device model files ship in the base archive. Earlier 9T snapshots can use a single root `release-files.sha256`. Mixing the two layouts fails verification. Imported and team directories remain external and untouched.

Recursive external checkouts may include the optional `IP/PLL/ics55_ecos_pll/` submodule. Release checksums take precedence there. Elsewhere, unlisted `.lib` and `.gds` files must match the [ICS55 base checksums](ecosup/ics55-v2-base-libs.sha256) for IO Liberty and device models.

For imported and shared PDKs, installing any analog files under `virtuoso/`, `pv/XRC/` or `techfile/nxtgrd/` requires the complete file set listed in `sha256/release-analog-files.sha256`. Digital-only installations work with or without this manifest.

### EMIR technology file

Since ECC #702, CLI runs that include `emir` require an explicit absolute path to an existing process technology file. For ICS55, an example is `<pdk_root>/techfile/tech/ICsprout55_TYP.tech`. ECOS Studio and the Web GUI configure this file automatically when they detect it on ICS55.

```sh
ecc param set emir.technology_file_path /absolute/path/to/process.tech
```

Append `--workspace NAME` to configure an existing workspace.

## Alpha, Nightly and recovery

`alpha` is the default channel and `stable` is its compatibility alias. The daily Nightly schedule uses `v<base>-nightly.<yyyymmdd>[.N]` and skips unchanged releases. Each signed snapshot binds the exact ECC build, tools and PDK. An ECC-only change reuses unchanged components. Use a tag from the signed channel history to restore a dated release. The tag below is an example.

```sh
ecosup install --channel nightly --mirror global
ecosup install --channel nightly --version v0.1.0-nightly.20261215
ecosup list --all
ecosup install --channel alpha
ecosup doctor --repair
```

An upgrade must pass signature, content, protocol, dependency and PDK checks before activation. A failed check leaves the old active pointer in place. For an earlier installed environment, run `ecosup exec --snapshot <digest> -- ecc version --json`. Keep the last known good release until the new one has passed a real workload. The installer only discovers legacy receipts and directories.

## Shared CLI and Studio storage

Both products must use the same `ECOS_HOME` or XDG roots. Installing CLI first lets Studio reuse verified trees. Installing Studio first gives CLI the same benefit, including a verified Sizer seed copied out of the AppImage mount. The two active pointers remain independent. The terminal entry points correspond to `ecosup exec --profile cli -- ecc` and `ecosup exec --profile studio -- ecc`. Workspaces can pin a snapshot digest for an entire job. See the [ecosup guide](ecosup/README.md) for paths, trust configuration, repair and NDJSON.

### Reclaim local storage

Preview with `ecosup gc --dry-run --json`, then run `ecosup gc` to reclaim unused trees, managed PDK views, archives and partial downloads older than an hour. Active installations, live or recent leases and the two most recent distinct bindings per product are protected. Use `--keep-recent N` to adjust that history. GC keeps binding and snapshot metadata. Older versions and archives staged only by `fetch` may need downloading again before offline use. Integrity checks cover historical bindings, so `doctor --repair` can restore data that GC removed.

## Develop and test

```sh
cargo fmt --manifest-path ecosup/Cargo.toml -- --check
cargo test --offline --manifest-path ecosup/Cargo.toml
sh -n templates/ecc-installer.sh.in
```

## Generate and publish

Rules (metadata, version sources, templates) live in `nix/toolchain.toml`; the resolved version/url/sha256/size pins live in `nix/_sources/generated.json` (nvfetcher lock format, see `nix/patches/nvfetcher-lock-fields.md`). The installer source is `templates/ecc-installer.sh.in`.

```sh
nix fmt                          # format Nix, Python, TOML, YAML, and shell
nix build .#ecc-installer        # write ecc-installer.sh; does not fetch real archives
nix run .#bump                   # check upstream for all 21 components and refresh the lock file
nix run .#bump -- --only slang   # bump one component exactly (others stay untouched)
nix run .#bump -- --dry-run      # report drift without writing
nix run .#bump -- pin ecc v<tag> # lock ecc to an exact tag for this run
nix run .#publish-oss -- v<tag>  # PUT the immutable versioned object; advance latest by SemVer 2.0.0
nix run .#publish-registry-oss   # PUT the registry as the mutable tools/registry.json object; verify the anonymous read
```

`bump` rewrites only `nix/_sources/generated.json`; rules and metadata stay hand-edited in `nix/toolchain.toml`. The 6 mutable `-latest` entries are re-prefetched whenever they are inside the selection; entries outside it are carried over, with one coupled update: selecting ECC also resolves OSS CAD Suite from the selected ECC tag’s `.github/revision.toml`. The supported stable tags alpha.11 and alpha.12 predate that file and retain the verified 2026-08-27 archive. `pin` overrides one component's version source for the run. Pin ECC to select its suite. The release command `nix run .#update-ecc -- <tag>` uses the same atomic update. A full bump of the prerelease components (ecc, sizer) needs `GITHUB_TOKEN` (or `GH_TOKEN`) in the environment for nvchecker's GitHub API calls. A scheduled workflow (`auto-bump.yml`) runs a full bump daily and opens or updates the `bot/lock-bump` PR when locks drift; the bump run itself gates on `nix flake check` and registry URL checks.

Publishing needs `OSS_ACCESS_KEY_ID` and `OSS_ACCESS_KEY_SECRET` plus the bucket coordinates `OSS_BUCKET`, `OSS_ENDPOINT`, and `OSS_PUBLIC_BASE`; CI reads all five from repository secrets. A versioned object cannot be overwritten with different bytes. `latest` never moves to an older SemVer.

## Nightly builds

The v1 release unit is a signed component snapshot. Scheduled CI gathers successful upstream builds, records commit and ABI information, and publishes only after regional verification and combination tests. Release testing requires a clean HOME/XDG, the actual signed registry and packages, and a full GCD RTL-to-GDS run. Legacy aggregate bundles may still be published during migration. The v1 client reads static channels and immutable objects.

Changes to installer templates, rules, locks or rendering inputs on main trigger `publish-installer.yml`. The generated script carries an independent numeric `INSTALLER_REVISION` from the source commit timestamp. Each immutable revision is stored at `installers/ecc/v<ECC version>/r<revision>/ecc-installer.sh`. The stable latest URL advances by ECC SemVer and then by revision. Scripts published before revisions compare as revision zero. Previously published tag URLs remain available. Reverting a template change on main creates a newer revision for the same ECC. The auto-publish job runs on the `installer-deploy` environment — configure a required reviewer on it in the repository settings so every installer release gets an explicit human approval. The built script is uploaded as the `ecc-installer` workflow artifact before the gate, so the reviewer can download the exact bytes that will be published; the publish job re-checks that the artifact's `ECC_VERSION` matches the lock tag. Manual dispatches run on the unprotected `installer-manual` environment; the dispatch itself is the approval.


## `nix flake check`

Default checks do not download the real ECC, OSS CAD Suite, or PDK archives.

| check | What it covers |
|---|---|
| `semver` | SemVer 2.0.0 order: `0.1.0-alpha.10` < `alpha.11` < `0.1.0`; numeric ident `0`; build metadata ignored |
| `installer-render` | Render the installer from the current TOML; reject darwin / empty Liberty lists; no leftover placeholders |
| `publish` | `latest` policy: missing → advance, older → keep, same ECC version → compare installer revisions, equal revision + differing bytes → reject, malformed `ECC_VERSION` → reject |
| `nightly-syntax` | `bash -n` and `shellcheck` on the nightly driver and recipes, plus unit assertions for the bash SemVer compare and decimal increment |
| `nightly-latest` | Offline rolling-release publication: legacy bootstrap, cached assets, version ordering, repeat runs, partial-upload recovery, and download/checksum failures |
| `actionlint` | `actionlint` over `.github/workflows` (expression validity, context availability) |
| `archive` | `tarfile` safety on synthetic tars: traversal, absolute paths, control characters, escaping links, FIFOs, empty Liberty inventories |
| `installer-syntax` | `dash -n`, `bash -n`, and `shellcheck -s dash -S error` on the generated script |
| `installer-e2e` | Installer fixtures and rendering integration. Run the Rust tests above for the v1 download and activation protocol. |
| `runner-manifest-render` | Validate the separate `nix build .#runner-manifest` output for `ecc_web` against schema v1, including ICS55 2.0.0, seven supplements and both MPC contracts |
| `registry-render` | Build `tool-registry.json` from the manifest: entity counts, supported ECC versions and a single version for the other tools, PDK package shape, CNB mirror fields (only for available mirrors), dependency closure, retired-field rejection, plus negative eval cases for the closed field sets |
| `registry-url-tests` | Offline unit tests for the URL checker (HEAD with ranged GET fallback, redirect handling, traversal and empty-URL coverage) |
| `lock-edit` | `lock-edit` updates one lock entry atomically without touching decoy entries or the canonical formatting; missing entries fail without touching the file |
| `treefmt` | `treefmt` dry-run: nixfmt, ruff, taplo, yamlfmt, shfmt, ormolu |

`nix develop` provides `treefmt`, `dash`, and `shellcheck`. `nix fmt` runs the same formatters as the `treefmt` check.

## Compatibility registry publishing

`nix/toolchain.toml` (rules) and `nix/_sources/generated.json` (locks) define the installer and the shared tool entries. `nix build .#tool-registry` projects the merged model to `tool-registry.json` (`schema_version` 2). The ICS55 entry identifies the installed main revision by its complete Git SHA. The seven upstream supplementary archives supply the 9T tiers. The signed backend suite includes Sizer and Kepler Formal. The current ECC lock is first; `nix/modules/core/ecc-supported.json` retains exact release assets for older Studio clients. The automatic ECC bump carries forward the outgoing registry entries; for a manual bump include the outgoing entry while it is supported.

ECC-FE discovery continues to read upstream latest tags. The published registry points to immutable archives under `tools/assets/<sha256>/`. Deploy verifies locked size and digest before uploading a missing asset and verifies the public copy before publishing the registry. Clients detect updates through changes to the registry digest. PR checks use `nix build .#upstream-registry` to probe source URLs before new snapshot objects exist.

Registry assets with a CNB mirror carry `cnb_url` next to `url` so ECOS Studio can switch sources when GitHub is unreachable. The public registry uses an OSS copy of the pinned PDK main archive and includes the original GitHub URL in `mirrors` as a fallback. The upstream Git mirror can lag behind main. The seven GDS and NLDM release archives retain their byte-identical CNB mirrors. Components without a CNB mirror omit `cnb_url`.

Two URLs serve the same bytes:

- Canonical: `https://release.openecos.com/tools/registry.json` (OSS bucket for compatibility clients)
- Legacy: `https://emin017.github.io/ecos-registry/tool-registry.json` (still hardcoded in released Studio builds)

`publish-registry.yml` runs on every push to main that touches `nix/**`, `lib/**`, `flake.nix`, or the workflow itself: it builds the JSON, publishes it to the OSS bucket (`nix run .#publish-registry-oss`, a mutable `tools/registry.json` object verified by anonymous read-back, like `installers/ecc/latest`), polls the canonical URL until it serves the built sha256, then force-pushes the fixed branch `bot/tool-registry-sync` in `Emin017/ecos-registry` and opens or updates a pull request whose body carries the artifact sha256. The final verification checks both public endpoints against the built checksum. A pending legacy sync PR can leave this check red; merge the sync and rerun the verification job after Pages deploys. The OSS publish reads the same five `OSS_*` repository secrets as the installer publish. The workflow also needs the repository secret `REGISTRY_SYNC_TOKEN`: a fine-grained PAT scoped to `Emin017/ecos-registry` only, with Contents: read and write plus Pull requests: read and write.

Publishes triggered by a merged `bot/lock-bump` PR publish on the `registry-deploy` environment instead of the `registry-publish` one — configure a required reviewer on `registry-deploy` and leave `registry-publish` unprotected, so an auto-bump merge pauses for approval before anything is published; the single approval covers both the OSS publish and the legacy sync PR. The built JSON is uploaded as the `tool-registry` workflow artifact in the ungated build job, so the exact bytes are downloadable from the run page before approving.

`verify-urls.yml` runs daily and fails when the two URLs stop serving identical bytes (for example while a sync PR waits for review). `check.yml` runs `nix flake check` and probes every download URL on PRs and pushes to main.

Rollback: revert the offending commit on main and re-run `publish-registry.yml` — the OSS URL converges on the previous artifact immediately, and the legacy URL follows once the resulting sync PR is merged. In an emergency, revert `tool-registry.json` directly in `ecos-registry` main; the next sync PR restores the generated version. If a sync PR sits unmerged, the legacy URL stays on the old bytes and `verify-urls` fails until it merges.

Bumps: `nix run .#bump` refreshes every lock entry; `nix run .#bump -- pin ecc v<tag>` locks an exact ecc tag. `mpc-frame` tracks its upstream branch automatically on every full bump (its published version advances from the 0.1.0 seed to the commit form).
