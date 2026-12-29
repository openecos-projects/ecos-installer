use crate::{
    cli::{Product, Target},
    config::Config,
    contract::{self, Component, Snapshot},
    crypto, downloader, exec, materialize,
    mirror::Routes,
    pdk,
    profile::{self, Record},
    store,
};
use anyhow::{ensure, Context, Result};
use chrono::{DateTime, Utc};
use serde_json::{json, Value};
use std::{
    collections::{BTreeMap, BTreeSet},
    path::PathBuf,
};
#[derive(PartialEq, Clone, Copy)]
pub enum Mode<'a> {
    Resolve,
    Fetch,
    Install(Option<&'a str>),
}

#[derive(Debug, Clone)]
pub struct PdkResolution {
    pub source: &'static str,
    pub warnings: Vec<String>,
}

impl PdkResolution {
    pub fn managed() -> Self {
        Self {
            source: "managed",
            warnings: Vec::new(),
        }
    }

    fn none() -> Self {
        Self {
            source: "none",
            warnings: Vec::new(),
        }
    }
}

struct DiscoveredPdk {
    root: PathBuf,
    ownership: String,
    pdk_profile: Option<String>,
    source: &'static str,
}

pub struct Execution<'a> {
    pub seeds: BTreeMap<String, PathBuf>,
    pub mode: Mode<'a>,
    pub pdk: PdkResolution,
}

struct ExternalCandidate {
    path: PathBuf,
    ownership: String,
    pdk_profile: Option<String>,
    updated_at: Option<DateTime<Utc>>,
    is_pdk_import: bool,
    tie_key: String,
    label: String,
}

fn ignore_env_pdk() -> bool {
    std::env::var_os("ECOSUP_IGNORE_ENV_PDK").is_some_and(|v| {
        let s = v.to_string_lossy();
        let s = s.trim();
        !s.is_empty() && s != "0" && !s.eq_ignore_ascii_case("false")
    })
}

fn parse_timestamp(value: Option<&Value>) -> Option<DateTime<Utc>> {
    value
        .and_then(Value::as_str)
        .and_then(|s| DateTime::parse_from_rfc3339(s).ok())
        .map(|dt| dt.with_timezone(&Utc))
}

fn collect_registry_candidates(
    cfg: &Config,
    product: Product,
    warnings: &mut Vec<String>,
) -> Result<Vec<ExternalCandidate>> {
    let reg = profile::read_registry(cfg)?;
    let mut candidates = Vec::new();
    if let Some(entries) = reg.get("entries").and_then(Value::as_object) {
        for (id, entry) in entries {
            let Some(obj) = entry.as_object() else {
                continue;
            };
            let is_import = obj.get("kind").and_then(Value::as_str) == Some("pdk_import")
                || (obj.get("kind").is_none() && obj.get("snapshot_digest").is_none());
            if !is_import {
                continue;
            }
            let Some(root) = obj
                .get("pdk_root")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
            else {
                warnings.push(format!("ignoring malformed pdk_import registry entry {id}"));
                continue;
            };
            let Some(ownership) = obj
                .get("ownership")
                .and_then(Value::as_str)
                .filter(|o| profile::is_external_ownership(o))
            else {
                warnings.push(format!(
                    "ignoring pdk_import registry entry {id} ({root}) with unsupported ownership"
                ));
                continue;
            };
            candidates.push(ExternalCandidate {
                path: PathBuf::from(root),
                ownership: ownership.to_owned(),
                pdk_profile: None,
                updated_at: parse_timestamp(obj.get("updated_at")),
                is_pdk_import: true,
                tie_key: id.clone(),
                label: format!("pdk import record ({root})"),
            });
        }
    }

    let sibling = match product {
        Product::Cli => Product::Studio,
        Product::Studio => Product::Cli,
    };
    match profile::pointer(cfg, sibling) {
        Ok(Some(ptr)) => match profile::record_at(cfg, &Some(ptr.clone())) {
            Ok(Some(rec)) => {
                if profile::is_external_ownership(&rec.ownership) {
                    if let Some(root) = rec.pdk_root {
                        let label =
                            format!("active {} profile ({})", sibling.name(), root.display());
                        candidates.push(ExternalCandidate {
                            path: root,
                            ownership: rec.ownership,
                            pdk_profile: rec.pdk_profile,
                            updated_at: parse_timestamp(ptr.get("updated_at")),
                            is_pdk_import: false,
                            tie_key: format!("sibling:{}", sibling.name()),
                            label,
                        });
                    } else {
                        warnings.push(format!(
                            "skipping active {} external profile because pdk_root is missing",
                            sibling.name()
                        ));
                    }
                }
            }
            Ok(None) => (),
            Err(err) => warnings.push(format!(
                "skipping active {} profile for external PDK reuse: {err:#}",
                sibling.name()
            )),
        },
        Ok(None) => (),
        Err(err) => warnings.push(format!(
            "skipping active {} profile for external PDK reuse: {err:#}",
            sibling.name()
        )),
    }

    candidates.sort_by(|a, b| {
        b.updated_at
            .cmp(&a.updated_at)
            .then_with(|| b.is_pdk_import.cmp(&a.is_pdk_import))
            .then_with(|| a.path.cmp(&b.path))
            .then_with(|| a.tie_key.cmp(&b.tie_key))
    });
    Ok(candidates)
}

fn discover_external_pdk(
    cfg: &Config,
    product: Product,
    warnings: &mut Vec<String>,
) -> Result<Option<DiscoveredPdk>> {
    let candidates = collect_registry_candidates(cfg, product, warnings)?;
    let mut seen = BTreeSet::new();
    for cand in candidates {
        if !cand.path.is_absolute() {
            warnings.push(format!(
                "skipping registered external PDK from {}: path must be absolute",
                cand.label
            ));
            continue;
        }
        let dedup_key = cand
            .path
            .canonicalize()
            .unwrap_or_else(|_| cand.path.clone());
        if !seen.insert(dedup_key) {
            continue;
        }
        let required_profile = cand.pdk_profile.as_deref().unwrap_or(pdk::STANDARD);
        match materialize::validate_external_root(cfg, &cand.path, Some(required_profile)) {
            Ok(root) => {
                return Ok(Some(DiscoveredPdk {
                    root,
                    ownership: cand.ownership,
                    pdk_profile: cand.pdk_profile,
                    source: "registry",
                }));
            }
            Err(err) => warnings.push(format!(
                "skipping registered external PDK from {}: {err:#}; repair the directory, re-run ecosup pdk import, or pass --managed-pdk",
                cand.label
            )),
        }
    }

    if !ignore_env_pdk() {
        for var in ["ECC_PDK_ROOT", "CHIPCOMPILER_ICS55_PDK_ROOT"] {
            let Some(raw) = std::env::var_os(var) else {
                continue;
            };
            if raw.is_empty() || raw.to_str().is_some_and(|s| s.trim().is_empty()) {
                continue;
            }
            let path = PathBuf::from(&raw);
            if !path.is_absolute() {
                warnings.push(format!(
                    "ignoring {var}={}: external PDK path must be absolute",
                    path.display()
                ));
                continue;
            }
            let dedup_key = path.canonicalize().unwrap_or_else(|_| path.clone());
            if !seen.insert(dedup_key) {
                continue;
            }
            match materialize::validate_external_root(cfg, &path, Some(pdk::STANDARD)) {
                Ok(root) => {
                    return Ok(Some(DiscoveredPdk {
                        root,
                        ownership: "shared-readonly".into(),
                        pdk_profile: None,
                        source: "env",
                    }));
                }
                Err(err) => warnings.push(format!("ignoring {var}={}: {err:#}", path.display())),
            }
        }
    }

    Ok(None)
}

pub fn run(cfg: &Config, target: Target, mode: Mode) -> Result<()> {
    profile::guarded(
        cfg,
        target.profile,
        matches!(mode, Mode::Install(_)),
        |guard| prepare(cfg, target, mode, guard),
    )
}

fn prepare(
    cfg: &Config,
    target: Target,
    mode: Mode,
    guard: &mut profile::ActiveGuard,
) -> Result<()> {
    if let Some(expected) = &target.expected_snapshot {
        contract::digest(expected)?;
    }
    let routes = Routes::load(cfg)?;
    let (digest, s, channel) = routes.resolve(
        cfg,
        target.channel(),
        target.version.as_deref().or(target.nightly_tag.as_deref()),
    )?;
    guard.pin_channel(channel);
    if let Some(expected) = target.expected_snapshot {
        ensure!(
            digest == expected,
            "SNAPSHOT_MISMATCH expected {expected}, got {digest}"
        );
    }
    let profile = match target.profile {
        Product::Cli => format!("cli-{}", crypto::role(&s.channel)?),
        Product::Studio => format!("studio-{}", s.release_tag.trim_start_matches('v')),
    };
    let old = guard.previous(cfg, None)?;
    let with_agent =
        target.with_agent || (!target.ecc_only && old.as_ref().is_some_and(|r| r.with_agent));
    let with_cpu_sim =
        target.with_cpu_sim || (!target.ecc_only && old.as_ref().is_some_and(|r| r.with_cpu_sim));
    let ecc_only = target.ecc_only
        || (!with_agent
            && !with_cpu_sim
            && !target.with_toolchain
            && target.shared_pdk.is_none()
            && !target.managed_pdk
            && target.pdk_profile.is_none()
            && old.as_ref().is_some_and(|r| r.ecc_only));
    let suite = if ecc_only {
        "ecc_only"
    } else if with_agent {
        "studio_agent"
    } else {
        "backend_default"
    };
    let mut trees = BTreeMap::new();
    let mut suites = vec![suite];
    if with_cpu_sim {
        suites.push("frontend_cpu_sim");
    }
    for name in suites {
        let ids = s
            .suites
            .get(name)
            .with_context(|| format!("snapshot {} lacks suite {name}", s.release_tag))?;
        for id in ids {
            if id.starts_with("pdk:") || id.starts_with("pdk_pkg:") {
                continue;
            }
            let c = s
                .components
                .get(id)
                .with_context(|| format!("missing {id}"))?;
            trees.insert(id.clone(), c.tree_sha256.clone());
        }
    }
    ensure!(trees.contains_key("ecc"), "invalid suite");
    for id in ["ecos-agent", "ecc-fe", "slang", "verilator"] {
        ensure!(
            trees.contains_key(id) == with_agent,
            "unexpected {id} selection for {suite}"
        );
    }
    ensure!(
        trees.contains_key("riscv-toolchain") == with_cpu_sim,
        "invalid CPU simulation suite"
    );
    let mut r = Record {
        profile,
        snapshot_digest: digest,
        channel: s.channel.clone(),
        release_tag: s.release_tag.clone(),
        ecc_only,
        with_agent,
        with_cpu_sim,
        pdk_profile: None,
        ccs: vec![],
        pdk_root: None,
        ownership: "managed".into(),
        view: None,
        trees,
        env: BTreeMap::new(),
    };
    let has_pdk_seed = target.seed.iter().any(|seed| {
        seed.split_once('=')
            .is_some_and(|(id, _)| id.starts_with("pdk_pkg:"))
    });
    let mut pdk_res = PdkResolution::none();
    if !ecc_only || (!target.ecc_only && old.as_ref().is_some_and(|r| r.pdk_profile.is_some())) {
        let prev_with_pdk = old
            .as_ref()
            .filter(|prev| prev.pdk_profile.is_some() || prev.pdk_root.is_some());
        if let Some(path) = target.shared_pdk {
            let tier = target
                .pdk_profile
                .as_ref()
                .map(|t| format!("ics55-9t-{t}"))
                .or_else(|| prev_with_pdk?.pdk_profile.clone())
                .unwrap_or_else(|| pdk::STANDARD.into());
            let root = materialize::validate_external_root(cfg, &path, Some(&tier))
                .with_context(|| {
                    format!(
                        "invalid --shared-pdk {}; repair the ics55-v2 PDK checkout or install with --managed-pdk",
                        path.display()
                    )
                })?;
            r.pdk_profile = Some(tier);
            r.pdk_root = Some(root);
            r.ownership = "shared-readonly".into();
            r.ccs.clear();
            pdk_res.source = "flag";
        } else if target.managed_pdk {
            r.pdk_profile = Some(
                target
                    .pdk_profile
                    .as_ref()
                    .map(|t| format!("ics55-9t-{t}"))
                    .or_else(|| prev_with_pdk?.pdk_profile.clone())
                    .unwrap_or_else(|| pdk::STANDARD.into()),
            );
            if let Some(prev) = prev_with_pdk.filter(|p| p.ownership == "managed") {
                r.ccs = prev.ccs.clone();
            }
            r.ownership = "managed".into();
            r.pdk_root = None;
            pdk::layers(&s, &mut r)?;
            pdk_res.source = "managed";
        } else if let Some(prev) = prev_with_pdk {
            if prev.ownership != "managed" {
                ensure!(
                    profile::is_external_ownership(&prev.ownership),
                    "unsupported active PDK ownership '{}'; pass --managed-pdk or --shared-pdk to repair",
                    prev.ownership
                );
                let prev_root = prev.pdk_root.as_ref().context(
                    "active external profile lacks pdk_root; pass --managed-pdk or --shared-pdk to repair",
                )?;
                if target.pdk_profile.is_some() {
                    anyhow::bail!(
                        "active profile is already bound to external PDK {} ({}); omit --pdk-profile to keep reusing it, or pass --managed-pdk to switch to a managed PDK download",
                        prev_root.display(),
                        prev.ownership
                    );
                }
                let tier = prev
                    .pdk_profile
                    .clone()
                    .unwrap_or_else(|| pdk::STANDARD.into());
                let root = materialize::validate_external_root(cfg, prev_root, Some(&tier))
                    .with_context(|| {
                        format!(
                            "active external PDK at {} failed verification; restore the ics55-v2 checkout, pass --shared-pdk <dir>, or pass --managed-pdk",
                            prev_root.display()
                        )
                    })?;
                r.pdk_profile = Some(tier);
                r.pdk_root = Some(root);
                r.ownership = prev.ownership.clone();
                r.ccs.clear();
                pdk_res.source = "active";
            } else {
                r.pdk_profile = Some(
                    target
                        .pdk_profile
                        .as_ref()
                        .map(|t| format!("ics55-9t-{t}"))
                        .or_else(|| prev.pdk_profile.clone())
                        .unwrap_or_else(|| pdk::STANDARD.into()),
                );
                r.ccs = prev.ccs.clone();
                r.ownership = "managed".into();
                pdk::layers(&s, &mut r)?;
                pdk_res.source = "managed";
            }
        } else if target.pdk_profile.is_none() && !has_pdk_seed {
            if let Some(found) = discover_external_pdk(cfg, target.profile, &mut pdk_res.warnings)?
            {
                r.pdk_profile = Some(found.pdk_profile.unwrap_or_else(|| pdk::STANDARD.into()));
                r.pdk_root = Some(found.root);
                r.ownership = found.ownership;
                r.ccs.clear();
                pdk_res.source = found.source;
            } else {
                r.pdk_profile = Some(pdk::STANDARD.into());
                r.ownership = "managed".into();
                pdk::layers(&s, &mut r)?;
                pdk_res.source = "managed";
            }
        } else {
            r.pdk_profile = Some(
                target
                    .pdk_profile
                    .as_ref()
                    .map(|t| format!("ics55-9t-{t}"))
                    .unwrap_or_else(|| pdk::STANDARD.into()),
            );
            r.ownership = "managed".into();
            pdk::layers(&s, &mut r)?;
            pdk_res.source = "managed";
        }
    }
    if matches!(mode, Mode::Install(_)) {
        // Validate the registry before downloading so corrupt state fails fast.
        profile::read_registry(cfg)?;
    }
    let mut seeds = BTreeMap::new();
    for seed in target.seed {
        let (id, path) = seed.split_once('=').context("--seed ID=PATH")?;
        ensure!(
            r.trees.contains_key(id)
                && !path.is_empty()
                && seeds.insert(id.to_owned(), PathBuf::from(path)).is_none(),
            "unknown or duplicate seed {id}"
        );
    }
    execute(
        cfg,
        &routes,
        &s,
        r,
        guard,
        Execution {
            seeds,
            mode,
            pdk: pdk_res,
        },
    )
}
fn plan(
    cfg: &Config,
    s: &Snapshot,
    r: &Record,
    seeds: &BTreeMap<String, PathBuf>,
    mode: Mode,
    pdk_res: &PdkResolution,
) -> Result<(Value, BTreeSet<String>)> {
    let mut verified = BTreeSet::new();
    let mut components = vec![];
    let (mut download, mut reused, mut peak, mut scratch) = (0u64, 0u64, 0u64, 0u64);
    let mut cold = true;
    for id in r.trees.keys() {
        let c = &s.components[id];
        let ready = mode != Mode::Fetch && store::checked_tree(cfg, c).unwrap_or(false);
        let valid_seed = mode != Mode::Fetch
            && !ready
            && seeds.get(id).is_some_and(|p| {
                if p.is_dir() {
                    store::tree_hash(p, c.read_only_data).is_ok_and(|h| h == c.tree_sha256)
                } else {
                    store::valid_archive(p, c).unwrap_or(false)
                }
            });
        let local = ready || valid_seed || downloader::cached(cfg, c)?.is_some();
        if local {
            reused = reused.saturating_add(c.size);
        } else {
            download = download.saturating_add(c.size);
            scratch = scratch.max(c.size);
        }
        if ready {
            verified.insert(id.clone());
            cold = false;
        }
        let unpacked = c
            .unpacked_size
            .unwrap_or_else(|| c.size.saturating_mul(if c.read_only_data { 10 } else { 4 }));
        if mode != Mode::Fetch {
            if !ready {
                peak = peak.saturating_add(unpacked);
            }
            if cfg.opt.materialize == "copy" && c.read_only_data {
                peak = peak.saturating_add(unpacked);
            }
        }
        components.push(json!({"id":id,"action":if local{"reuse"}else{"download"},"bytes":c.size}));
    }
    peak = peak.saturating_add(download).saturating_add(scratch);
    if cold && !r.ecc_only && r.view.is_some() && mode != Mode::Fetch {
        peak = peak.max(if r.pdk_profile.as_deref() == Some("ics55-9t-full") {
            15 << 30
        } else {
            6 << 30
        });
    }
    let free = fs2::available_space(&cfg.data)?;
    let cache_free = fs2::available_space(&cfg.cache)?;
    let pdk_ownership = if r.pdk_profile.is_none() && r.pdk_root.is_none() {
        Value::Null
    } else {
        json!(r.ownership)
    };
    let mut plan_value = json!({
        "snapshot_digest": r.snapshot_digest,
        "profile": r.profile,
        "pdk_profile": r.pdk_profile,
        "pdk_ownership": pdk_ownership,
        "pdk_root": r.pdk_root,
        "pdk_source": pdk_res.source,
        "target_dir": cfg.data,
        "download_bytes": download,
        "reused_bytes": reused,
        "required_disk_bytes": peak,
        "available_disk_bytes": free,
        "cache_available_bytes": cache_free,
        "disk_ok": free >= peak && cache_free >= scratch,
        "components": components,
    });
    if !pdk_res.warnings.is_empty() {
        plan_value["pdk_warnings"] = json!(pdk_res.warnings);
    }
    Ok((plan_value, verified))
}
pub fn ensure_tree(
    cfg: &Config,
    routes: &Routes,
    id: &str,
    c: &Component,
    seed: Option<&PathBuf>,
) -> Result<()> {
    if store::checked_tree(cfg, c).unwrap_or(false) {
        return Ok(());
    }
    if let Some(path) = seed {
        if store::publish_tree(cfg, id, c, Some(path), "local-seed").is_ok() {
            return Ok(());
        }
        if cfg.opt.offline && downloader::cached(cfg, c)?.is_none() {
            anyhow::bail!("SHA_MISMATCH seed {id}");
        }
    }
    let (variant, url) = downloader::fetch(cfg, routes, id, c)?;
    store::publish_tree(cfg, id, &variant, None, &url)
}
pub fn execute(
    cfg: &Config,
    routes: &Routes,
    s: &Snapshot,
    mut r: Record,
    guard: &mut profile::ActiveGuard,
    exec_opts: Execution<'_>,
) -> Result<()> {
    let Execution { seeds, mode, pdk } = exec_opts;
    let _lease = cfg.lease(
        json!({"pid":std::process::id(),"snapshot_digest":r.snapshot_digest,"trees":r.trees}),
    )?;
    for warning in &pdk.warnings {
        eprintln!("ecosup: warning: {warning}");
    }
    let (plan, verified) = plan(cfg, s, &r, &seeds, mode, &pdk)?;
    let ok = plan["disk_ok"] == true;
    cfg.emit("plan", plan);
    if mode == Mode::Resolve {
        return Ok(());
    }
    ensure!(ok, "INSUFFICIENT_DISK");
    for id in r.trees.keys() {
        let c = &s.components[id];
        if mode == Mode::Fetch {
            downloader::fetch(cfg, routes, id, c)?;
        } else if !verified.contains(id) {
            ensure_tree(cfg, routes, id, c, seeds.get(id))?;
        }
    }
    let Mode::Install(expected_binding) = mode else {
        cfg.emit(
            "complete",
            json!({"ok":true,"snapshot_digest":r.snapshot_digest}),
        );
        return Ok(());
    };
    if let Some(spec) = &r.view {
        r.pdk_root = Some(materialize::build(cfg, spec, false)?);
    }
    r.bind(cfg).context("SELF_CHECK_FAILED")?;
    exec::self_check(cfg, &r, s).context("SELF_CHECK_FAILED")?;
    guard.activate(cfg, &r, expected_binding)?;
    cfg.emit("complete", r.result()?);
    Ok(())
}
