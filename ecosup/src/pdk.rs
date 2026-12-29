use crate::{
    cli::Pdk,
    config::Config,
    contract::{self, Snapshot},
    exec, install,
    materialize::{self, Layer, View},
    mirror::Routes,
    profile::{self, Record},
};
use anyhow::{ensure, Context, Result};
use serde_json::json;
use std::collections::BTreeMap;

pub const STANDARD: &str = "ics55-9t-standard";
const FULL: &str = "ics55-9t-full";

// Full 9T snapshots can contain the seven original upstream archives instead of tiers.
fn upstream_packages() -> BTreeMap<String, String> {
    let mut packages = BTreeMap::from([(
        "pdk_pkg:ICsprout_55LLULP1225_IO_0901_gds".into(),
        "IP/IO".into(),
    )]);
    for vt in ["HVT", "LVT", "SVT"] {
        let cell = format!("ICsprout55_SC9T_BASIC_{vt}");
        for kind in ["gds", "liberty_nldm"] {
            packages.insert(
                format!("pdk_pkg:{cell}_{kind}"),
                format!("IP/STD_cell/{cell}"),
            );
        }
    }
    packages
}

pub fn layers(s: &Snapshot, r: &mut Record) -> Result<()> {
    let tier = r.pdk_profile.as_mut().context("PDK tier")?;
    let upstream = upstream_packages();
    let fallback = !s.components.contains_key("pdk_pkg:ics55-9t-nldm-core")
        && upstream.keys().all(|id| s.components.contains_key(id));
    let mut ids = if fallback {
        *tier = FULL.into();
        let mut ids = vec!["pdk_pkg:icsprout55-base".into()];
        ids.extend(upstream.keys().cloned());
        ids
    } else {
        s.pdk_profiles
            .get(tier)
            .with_context(|| format!("missing {tier}"))?
            .clone()
    };
    ensure!(!ids.is_empty(), "empty PDK profile");
    if !r.ccs.is_empty() {
        let ccs = s
            .pdk_profiles
            .get("ics55-9t-ccs")
            .context("no CCS layers")?;
        for filter in &r.ccs {
            let matches: Vec<_> = ccs
                .iter()
                .filter(|id| filter == "all" || id.split('-').any(|s| s == filter))
                .collect();
            ensure!(!matches.is_empty(), "missing CCS {filter}");
            for id in matches {
                if !ids.contains(id) {
                    ids.push(id.clone());
                }
            }
        }
    }
    let mut layers = vec![];
    for id in ids {
        let c = s
            .components
            .get(&id)
            .with_context(|| format!("missing {id}"))?;
        ensure!(
            c.read_only_data && id.starts_with("pdk_pkg:"),
            "not read-only PDK: {id}"
        );
        r.trees.insert(id.clone(), c.tree_sha256.clone());
        let dest = if fallback && c.dest.is_empty() {
            upstream.get(&id).cloned().unwrap_or_default()
        } else {
            c.dest.clone()
        };
        layers.push(Layer {
            id,
            tree_sha256: c.tree_sha256.clone(),
            dest,
        });
    }
    r.view = Some(View {
        schema_version: 1,
        kind: "pdk".into(),
        pdk_profile: tier.clone(),
        layers,
    });
    Ok(())
}

pub fn run(cfg: &Config, op: Pdk) -> Result<()> {
    match op {
        Pdk::Status { profile } => {
            let pointer = profile::pointer(cfg, profile)?;
            let mut result = if let Some(rec) = profile::record_at(cfg, &pointer)? {
                let mut result = rec.result()?;
                // Legacy records may serialize differently after applying defaults.
                result["binding"] = json!(profile::pointer_id(&pointer));
                result
            } else {
                json!({"ok":true,"pdk_root":null})
            };
            result["registry"] = crate::legacy::registry(cfg)?;
            cfg.emit("complete", result);
        }
        Pdk::Import {
            dir,
            shared_readonly,
            profile: product,
        } => profile::guarded(cfg, product, true, |guard| {
            let current = guard.previous(cfg, None)?;
            let required_profile = current
                .as_ref()
                .and_then(|rec| rec.pdk_profile.as_deref())
                .unwrap_or("ics55-9t-lite");
            let root = materialize::validate_external_root(cfg, &dir, Some(required_profile))
                .with_context(|| {
                    format!(
                        "cannot import external ICS55 PDK at {}; fix the ics55-v2 checkout or run ecosup install --managed-pdk",
                        dir.display()
                    )
                })?;
            let owner = if shared_readonly {
                "shared-readonly"
            } else {
                "imported"
            };
            if let Some(mut rec) = current {
                let routes = Routes::local();
                let snap = routes.snapshot(cfg, &rec.snapshot_digest, &rec.channel)?;
                rec.pdk_root = Some(root);
                rec.ownership = owner.into();
                rec.view = None;
                rec.ccs.clear();
                rec.trees.retain(|k, _| !k.starts_with("pdk_pkg:"));
                rec.pdk_profile.get_or_insert(STANDARD.into());
                rec.bind(cfg)?;
                exec::self_check(cfg, &rec, &snap).context("SELF_CHECK_FAILED")?;
                guard.activate(cfg, &rec, None)?;
                cfg.emit("complete", rec.result()?);
            } else {
                let entry = profile::register_pdk_import(cfg, &root, owner)?;
                cfg.emit("complete", entry);
            }
            Ok(())
        })?,
        Pdk::Add {
            tier,
            corner,
            expected_binding,
            profile: product,
        } => profile::guarded(cfg, product, true, |guard| {
            let expected_binding = expected_binding.as_deref();
            if let Some(expected) = expected_binding {
                contract::digest(expected)?;
            }
            let mut r = guard
                .previous(cfg, expected_binding)?
                .context("install a snapshot first")?;
            ensure!(
                !r.ecc_only,
                "cannot add PDK layers to an --ecc-only profile. Run ecosup install --profile {} --with-toolchain first",
                product.name()
            );
            ensure!(corner.is_none() || tier == "ccs", "--corner applies to ccs");
            let routes = Routes::load(cfg)?;
            let snap = routes.snapshot(cfg, &r.snapshot_digest, &r.channel)?;
            let order = ["ics55-9t-lite", STANDARD, FULL];
            let current = r
                .pdk_profile
                .as_deref()
                .and_then(|t| order.iter().position(|v| *v == t));
            let rank = match tier.as_str() {
                "lite" => 0,
                "standard" => 1,
                "ccs" => {
                    let filter = corner.unwrap_or("all".into());
                    if filter == "all" {
                        r.ccs.clear();
                    }
                    if !r.ccs.contains(&filter) {
                        r.ccs.push(filter);
                    }
                    current.unwrap_or(1)
                }
                _ => 2,
            };
            r.pdk_profile = Some(order[rank.max(current.unwrap_or(0))].into());
            r.trees.retain(|k, _| !k.starts_with("pdk_pkg:"));
            r.ownership = "managed".into();
            r.pdk_root = None;
            layers(&snap, &mut r)?;
            install::execute(
                cfg,
                &routes,
                &snap,
                r,
                guard,
                install::Execution {
                    seeds: Default::default(),
                    mode: install::Mode::Install(expected_binding),
                    pdk: install::PdkResolution::managed(),
                },
            )
        })?,
    }
    Ok(())
}
