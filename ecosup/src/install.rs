use crate::{
    cli::{Product, Target},
    config::{persistent, Config},
    contract::{self, Component, Snapshot},
    crypto, downloader, exec, materialize,
    mirror::Routes,
    pdk,
    profile::{self, Record},
    store,
};
use anyhow::{ensure, Context, Result};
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

pub fn run(cfg: &Config, target: Target, mode: Mode) -> Result<()> {
    if let Some(expected) = &target.expected_snapshot {
        contract::digest(expected)?;
    }
    let before = if target.expected_snapshot.is_some() {
        profile::pointer(cfg, target.profile)?
    } else {
        None
    };
    let routes = Routes::load(cfg)?;
    let (digest, s) = routes.resolve(
        cfg,
        target.channel(),
        target.version.as_deref().or(target.nightly_tag.as_deref()),
    )?;
    if let Some(expected) = target.expected_snapshot {
        if digest != expected {
            return profile::pin_error(
                cfg,
                target.profile,
                &before,
                anyhow::anyhow!("SNAPSHOT_MISMATCH expected {expected}, got {digest}"),
            );
        }
    }
    let profile = match target.profile {
        Product::Cli => format!("cli-{}", crypto::role(&s.channel)?),
        Product::Studio => format!("studio-{}", s.release_tag.trim_start_matches('v')),
    };
    let old = profile::active(cfg, target.profile)?;
    let with_agent =
        target.with_agent || (!target.ecc_only && old.as_ref().is_some_and(|r| r.with_agent));
    let with_cpu_sim =
        target.with_cpu_sim || (!target.ecc_only && old.as_ref().is_some_and(|r| r.with_cpu_sim));
    let ecc_only = target.ecc_only
        || (!with_agent
            && !with_cpu_sim
            && !target.with_toolchain
            && target.shared_pdk.is_none()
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
    if !ecc_only || (!target.ecc_only && old.as_ref().is_some_and(|r| r.pdk_profile.is_some())) {
        r.pdk_profile = Some(
            target
                .pdk_profile
                .as_ref()
                .map(|t| format!("ics55-9t-{t}"))
                .or_else(|| old.as_ref()?.pdk_profile.clone())
                .unwrap_or(pdk::STANDARD.into()),
        );
        if let Some(prev) = old.as_ref() {
            r.ccs = prev.ccs.clone();
            if prev.ownership != "managed" && target.pdk_profile.is_none() {
                r.pdk_root = prev.pdk_root.clone();
                r.ownership = prev.ownership.clone();
            }
        }
        if let Some(path) = target.shared_pdk {
            r.pdk_root = Some(path.canonicalize()?);
            r.ownership = "shared-readonly".into();
            r.ccs.clear();
        }
        if let Some(path) = &r.pdk_root {
            persistent(path)?;
            materialize::verify_external(path)?;
        } else {
            pdk::layers(&s, &mut r)?;
        }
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
    // P1-N18: Capture FULL canonical binding identity (snapshot_digest + profile + trees + view + pdk_root + env)
    // before mutating, and under the active-profile lock roll back ONLY if active drifted to OUR attempted binding
    // or became corrupt/absent (NEVER overwrite a different concurrent installer's newer valid binding!).
    let before_active_id = old.as_ref().and_then(|prev| profile::binding_id(prev).ok());
    let attempted_snapshot_digest = r.snapshot_digest.clone();
    let attempted_profile = r.profile.clone();
    if let Err(err) = execute(cfg, &routes, &s, r, target.profile, seeds, mode) {
        let mut rolled_back = false;
        let mut after_active: Result<Option<String>, ()> = Err(());
        // P1-N18: Acquire the profile active-binding lock fail-closed before calling
        // `activate_unlocked()`. If lock acquisition fails, NEVER mutate the active binding
        // unlocked and report Unknown previous-active state.
        if let Ok(_active_guard) = cfg.lock(&format!("active-{}", target.profile.name())) {
            let after_active_rec = profile::active(cfg, target.profile);
            after_active = after_active_rec
                .as_ref()
                .map(|opt| opt.as_ref().map(profile::binding_id).transpose())
                .map_err(|_| ())
                .and_then(|inner| inner.map_err(|_| ()));
            if let (Some(prev_rec), Some(prev_id)) = (old.as_ref(), before_active_id.as_deref()) {
                let owned_or_broken_drift = match (&after_active_rec, &after_active) {
                    (Ok(Some(cur_rec)), Ok(Some(cur_id))) => {
                        // Only roll back if the active binding drifted to our own attempted install
                        // (matching snapshot_digest + profile), never clobbering another installer's newer binding!
                        cur_id != prev_id
                            && cur_rec.snapshot_digest == attempted_snapshot_digest
                            && cur_rec.profile == attempted_profile
                    }
                    (Ok(None), _) | (Err(_), _) | (_, Err(())) => true,
                    _ => false,
                };
                if owned_or_broken_drift
                    && profile::activate_unlocked(cfg, target.profile, prev_rec).is_ok()
                {
                    let rechecked = profile::active(cfg, target.profile)
                        .and_then(|opt| match opt {
                            Some(rec) => Ok(Some(profile::binding_id(&rec)?)),
                            None => Ok(None),
                        })
                        .map_err(|_| ());
                    if matches!(&rechecked, Ok(Some(cur_id)) if cur_id == prev_id) {
                        rolled_back = true;
                    }
                    after_active = rechecked;
                }
            }
        }
        let observed = crate::events::resolve_previous_active_state(
            before_active_id.as_deref(),
            match &after_active {
                Ok(opt) => Ok(opt.as_deref()),
                Err(()) => Err(()),
            },
            rolled_back,
        );
        return Err(anyhow::Error::new(
            crate::events::classify_error_with_state(&err, observed),
        ));
    }
    Ok(())
}
fn plan(
    cfg: &Config,
    s: &Snapshot,
    r: &Record,
    seeds: &BTreeMap<String, PathBuf>,
    mode: Mode,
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
    if cold && !r.ecc_only && mode != Mode::Fetch {
        peak = peak.max(if r.pdk_profile.as_deref() == Some("ics55-9t-full") {
            15 << 30
        } else {
            6 << 30
        });
    }
    let free = fs2::available_space(&cfg.data)?;
    let cache_free = fs2::available_space(&cfg.cache)?;
    Ok((
        json!({"snapshot_digest":r.snapshot_digest,"profile":r.profile,"pdk_profile":r.pdk_profile,
        "target_dir":cfg.data,"download_bytes":download,"reused_bytes":reused,"required_disk_bytes":peak,
        "available_disk_bytes":free,"cache_available_bytes":cache_free,"disk_ok":free>=peak && cache_free>=scratch,"components":components}),
        verified,
    ))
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
    product: Product,
    seeds: BTreeMap<String, PathBuf>,
    mode: Mode,
) -> Result<()> {
    let _lease = cfg.lease(
        json!({"pid":std::process::id(),"snapshot_digest":r.snapshot_digest,"trees":r.trees}),
    )?;
    let (plan, verified) = plan(cfg, s, &r, &seeds, mode)?;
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
    profile::activate(cfg, product, &r, expected_binding)?;
    cfg.emit("complete", r.result()?);
    Ok(())
}
