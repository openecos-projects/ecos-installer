# ecos-release

Generates and publishes the POSIX ECC installer. End users still install with `curl | sh`; they do not need Nix.

Supported platform: Linux x86_64, glibc ≥ 2.34.

## Install ECC

```sh
curl -fsSL https://release.openecos.com/installers/ecc/latest/ecc-installer.sh | sh
```

With OSS CAD Suite, the ICS55 main (9T) PDK, and ecc-sizer:

```sh
curl -fsSL https://release.openecos.com/installers/ecc/latest/ecc-installer.sh | sh -s -- --with-toolchain
```

`--download-source auto|github|cnb` selects the mirror (`auto` tries GitHub, then CNB). The PDK base's CNB mirror is a distinct git archive with its own SHA-256.

Nightly toolchain (ecc, ecc-sizer, kepler-formal, ICS55 PDK from the installer’s main-branch lock; repoints the `ecc` wrapper — rerun without `--nightly` to switch back):

```sh
curl -fsSL https://release.openecos.com/installers/ecc/latest/ecc-installer.sh | sh -s -- --nightly
```

`--nightly-tag vX.Y.Z-nightly.YYYYMMDD[.N]` pins a specific nightly and skips the releases API lookup. Use `--nightly --with-toolchain` to install the OSS CAD Suite locked by the nightly ECC commit. A bare `--nightly` reuses an existing installation of that suite when available. Only the newest nightly is mirrored to CNB, so `--download-source cnb` with an older tag falls back to GitHub. The installer reuses a bundled PDK only when its main commit matches the lock. Otherwise it installs the locked 9T PDK alongside the CLI. The receipt at `$XDG_CONFIG_HOME/ecc/ecc-receipt.json` (default `~/.config/ecc/ecc-receipt.json`) reports `pdk_root` and `pdk_revision`. Installed nightly trees live in `<data>/nightly/<tag>/`; installing a new tag removes the older trees.

If GitHub is unreachable, set a prefix that replaces `https://github.com`:

```sh
export ECC_GITHUB_BASE_URL=https://ghfast.top/https://github.com
curl -fsSL https://release.openecos.com/installers/ecc/latest/ecc-installer.sh | sh
```

CNB URLs are not rewritten. Direct OSS URLs skip Cloudflare and are not counted in Google Analytics.

Data lands in `$XDG_DATA_HOME/ecc` (or `~/.local/share/ecc`). The wrapper goes to `$XDG_BIN_HOME` or `~/.local/bin`. `ECC_INSTALL_DIR` overrides the data root and must be an absolute path.

The installer also enables shell completion for the login shell reported by
`$SHELL` (`bash`, `zsh`, or `fish`) by running `ecc --install-completion`.
Pass `--no-completion` to skip it, or run `ecc --install-completion` later.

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

`nightly.yml` builds ecos-studio and aggregates ecc, ecc-sizer, kepler-formal, and the ICS55 PDK every night, publishing **one dated prerelease on this repository** (oss-cad-suite-build style): `v0.1.0-nightly.<yyyymmdd>[.N]`, where `.N` is the same-day rerun suffix (auto-incremented past any colliding tag; `NIGHTLY_SUFFIX` overrides it). Aggregation over rebuilding: ecc ships the PyInstaller bundle artifact of the newest main commit with a green nightly CI check (the existing `ci.yml` schedule at 18:17 UTC — when no green run exists yet, ecc is skipped for the night and its content carries forward), ecc-sizer ships its repository's newest green CI artifact, kepler-formal ships its own repository's latest nightly prerelease (verified against its `.sha256` sidecar), and the PDK is assembled from the locked GitHub main commit plus the seven 9T archives listed in its release manifest. Only the ecos-studio AppImage is built from source (no upstream CI artifact exists for it), tracked to its default-branch HEAD. Published dated tags are never overwritten; the newest 14 dated nightlies are kept. Two assets per nightly (plus their sidecars):

- `ecc-cli-nightly-linux-x86_64.tar.gz` — the CLI toolchain bundle: `ecc/` PyInstaller onedir, `ecc-sizer/` and `kepler-formal/` portable runtimes, `pdk/` assembled ICS55 PDK. This is what `ecc-installer.sh --nightly` downloads
- `ecos-nightly-linux-x86_64.tar.gz` — the same plus `studio/`, the ECOS Studio AppImage, for manual one-stop downloads

The rolling `latest` prerelease provides fixed download URLs:

- [Full bundle](https://github.com/openecos-projects/ecos-installer/releases/download/latest/ecos-nightly-linux-x86_64.tar.gz)
- [CLI bundle](https://github.com/openecos-projects/ecos-installer/releases/download/latest/ecc-cli-nightly-linux-x86_64.tar.gz)

Each URL also has a `.sha256` sidecar. The `latest` assets are byte-identical to the newest dated nightly, selected by tag version; an older backfill cannot replace a newer bundle. The dated tag inside `ecos-manifest.toml` stays unchanged. This uses an explicit `latest` tag because GitHub's `/releases/latest/download/` redirect excludes prereleases. The rolling release is excluded from dated-nightly retention.

Every nightly publish updates this alias. Runs without new builds also repair a missing or incomplete alias. To bootstrap or repair it without rebuilding tools, dispatch `nightly.yml` with `tool: latest`, or run `nix run .#nightly-build -- latest` with the release token. This also supports older dated releases that have only the full bundle; their CLI URL becomes available once a nightly containing the CLI bundle is published.

The PDK recipe reads its package set and validation file list from a projection of `toolchain.toml`, so the assembled layout can never drift from what the installer produces. Each new nightly records the OSS CAD Suite date and SHA-256 from the exact ECC build commit, including carried-forward builds. The installer downloads that archive with `--with-toolchain` and checks the Yosys version and SystemVerilog frontend before switching the wrapper. Older manifests are resolved from their recorded ECC commit. Each bundle also carries an `ecos-manifest.toml` at its root — the machine interface for `ecc-installer.sh --nightly`: the tag, every tool's version and commit, and the PDK validation file list (the same `toolchain.toml` projection), rendered by `nix/modules/nightly.nix` and substituted at publish time.

The release body records each tool's full version (`<toolbase>-nightly.<date>.g<sha>`, with the base being the tool's next planned release; kepler-formal's version comes from its own nightly tag) and source commit, plus compare links against the previous nightly. A tool is rebuilt only when its HEAD moved or the recipe (`nightly/` tree hash, recorded in the body) changed; unchanged tools carry their content forward from the previous nightly's bundle, and when nothing moved at all no dated release is created.

The registry tracks stable tool releases. Packaged Studio can discover the standalone installer’s `ecc` wrapper and run the same CLI, including a nightly selected with `--nightly`. The installer consumes the nightly bundle (validated against the bundle's `ecos-manifest.toml`, so the checks cannot drift from the nightly assembly). The CNB mirror of this repository retains only the latest nightly, which matches the rolling semantics.

The builds are driven by `nix run .#nightly-build -- <all|ecc|ecc-sizer|kepler-formal|ecos-studio|pdk|release|latest>`, but nix only wraps the orchestration — aggregation downloads upstream artifacts and the one source build (ecos-studio) runs the repository's own Makefile, so published artifacts never reference `/nix/store`. Every artifact passes a smoke test before the release is created (the ecc tarball additionally runs on a clean ubuntu:24.04 container). The workflow runs as one serial job: ecc-sizer aggregates before ecos-studio because the AppImage bundles the sizer runtime, preferring that run's fresh artifact over the carried-forward one.

Manual triggers: `nightly.yml`'s `workflow_dispatch` takes `tool` (all, one tool, or `latest` to sync the rolling release), `force` (build even when HEAD is already covered), and `suffix` (same-day rerun). Tokens: the release itself uses the workflow's `GITHUB_TOKEN` (`contents: write` on this repository, injected only into the build step); the ecc and ecc-sizer recipes additionally need a `NIGHTLY_READ_TOKEN` repository secret — a read-only fine-grained PAT with Actions: read on `ecc` and `ecc-sizer` — to read ecc's nightly CI gate and download the two CI artifacts. kepler-formal reads a public repository and falls back to `GITHUB_TOKEN` when the read token is absent. Third-party build code (make, pnpm) never sees either token. For local runs, ecc needs docker for its clean-distro smoke test and ecos-studio expects an Ubuntu 22.04 host.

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
| `installer-e2e` | Fake archives over local HTTP: GitHub success, GitHub failure then CNB, checksum mismatch, unsupported platform, wrapper env, lock, receipt, toolchain fallback, plus the `--nightly` channel (latest-tag resolution, pinned tags, sidecar and manifest validation, OSS CAD reuse, old-tree pruning) |
| `registry-render` | Build `tool-registry.json` from the manifest: entity counts, supported ECC versions and a single version for the other tools, PDK package shape, CNB mirror fields (`cnb_url` presence against the model, base `cnb_sha256`, absence elsewhere), dependency closure, retired-field rejection, plus negative eval cases for the closed field sets |
| `registry-url-tests` | Offline unit tests for the URL checker (HEAD with ranged GET fallback, redirect handling, traversal and empty-URL coverage) |
| `lock-edit` | `lock-edit` updates one lock entry atomically without touching decoy entries or the canonical formatting; missing entries fail without touching the file |
| `treefmt` | `treefmt` dry-run: nixfmt, ruff, taplo, yamlfmt, shfmt, ormolu |

`nix develop` provides `treefmt`, `dash`, and `shellcheck`. `nix fmt` runs the same formatters as the `treefmt` check.

## Tool registry publishing

`nix/toolchain.toml` (rules) and `nix/_sources/generated.json` (locks) define the installer and the shared tool entries. `nix build .#tool-registry` projects the merged model to `tool-registry.json` (`schema_version` 2). The ICS55 entry identifies the installed main revision by its complete Git SHA. Its base archive and seven supplemental packages match the independent installer, including the RC extraction tables. Sizer is installer-only. The current ECC lock is first; `nix/modules/core/ecc-supported.json` retains exact release assets for older Studio clients. The automatic ECC bump carries forward the outgoing registry entries; for a manual bump include the outgoing entry while it is supported.

ECC-FE discovery continues to read upstream latest tags. The published registry points to immutable archives under `tools/assets/<sha256>/`. Deploy verifies locked size and digest before uploading a missing asset and verifies the public copy before publishing the registry. Clients detect updates through changes to the registry digest. PR checks use `nix build .#upstream-registry` to probe source URLs before new snapshot objects exist.

Assets with a CNB mirror carry `cnb_url` next to `url` so ECOS Studio can fall back to — or explicitly switch to — the CNB mirror when GitHub is unreachable. The PDK base additionally carries `cnb_sha256` because its CNB git archive has different bytes from the GitHub tarball, and `cnb_strip_prefix` (empty: extract at root) because the git archive lacks the GitHub wrapper directory; all other mirrors serve byte-identical assets and verify against the same `sha256`. Components without a mirror simply omit `cnb_url`.

Two URLs serve the same bytes:

- Canonical: `https://release.openecos.com/tools/registry.json` (OSS bucket; new Studio builds should use this)
- Legacy: `https://emin017.github.io/ecos-registry/tool-registry.json` (still hardcoded in released Studio builds)

`publish-registry.yml` runs on every push to main that touches `nix/**`, `lib/**`, `flake.nix`, or the workflow itself: it builds the JSON, publishes it to the OSS bucket (`nix run .#publish-registry-oss`, a mutable `tools/registry.json` object verified by anonymous read-back, like `installers/ecc/latest`), polls the canonical URL until it serves the built sha256, then force-pushes the fixed branch `bot/tool-registry-sync` in `Emin017/ecos-registry` and opens or updates a pull request whose body carries the artifact sha256. The final verification checks both public endpoints against the built checksum. A pending legacy sync PR can leave this check red; merge the sync and rerun the verification job after Pages deploys. The OSS publish reads the same five `OSS_*` repository secrets as the installer publish. The workflow also needs the repository secret `REGISTRY_SYNC_TOKEN`: a fine-grained PAT scoped to `Emin017/ecos-registry` only, with Contents: read and write plus Pull requests: read and write.

Publishes triggered by a merged `bot/lock-bump` PR publish on the `registry-deploy` environment instead of the `registry-publish` one — configure a required reviewer on `registry-deploy` and leave `registry-publish` unprotected, so an auto-bump merge pauses for approval before anything is published; the single approval covers both the OSS publish and the legacy sync PR. The built JSON is uploaded as the `tool-registry` workflow artifact in the ungated build job, so the exact bytes are downloadable from the run page before approving.

`verify-urls.yml` runs daily and fails when the two URLs stop serving identical bytes (for example while a sync PR waits for review). `check.yml` runs `nix flake check` and probes every download URL on PRs and pushes to main.

Rollback: revert the offending commit on main and re-run `publish-registry.yml` — the OSS URL converges on the previous artifact immediately, and the legacy URL follows once the resulting sync PR is merged. In an emergency, revert `tool-registry.json` directly in `ecos-registry` main; the next sync PR restores the generated version. If a sync PR sits unmerged, the legacy URL stays on the old bytes and `verify-urls` fails until it merges.

Bumps: `nix run .#bump` refreshes every lock entry; `nix run .#bump -- pin ecc v<tag>` locks an exact ecc tag. `mpc-frame` tracks its upstream branch automatically on every full bump (its published version advances from the 0.1.0 seed to the commit form).
