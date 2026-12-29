use crate::{
    cli::Product, config::Config, events, exec, install, materialize, mirror::Routes, profile,
    store,
};
use anyhow::{ensure, Context, Result};
use serde_json::json;
use std::{
    collections::{BTreeMap, BTreeSet},
    ffi::CString,
    os::unix::ffi::OsStrExt,
    path::Path,
};

fn noexec(path: &Path) -> Result<bool> {
    let name = CString::new(path.as_os_str().as_bytes())?;
    let mut v = std::mem::MaybeUninit::<libc::statvfs>::uninit();
    // SAFETY: statvfs receives a NUL-terminated path and writes the struct on success.
    unsafe {
        if libc::statvfs(name.as_ptr(), v.as_mut_ptr()) != 0 {
            return Err(std::io::Error::last_os_error().into());
        }
        Ok(v.assume_init().f_flag & libc::ST_NOEXEC != 0)
    }
}
pub fn run(cfg: &Config, verify: bool, repair: bool) -> Result<()> {
    use events::PreviousActiveState::*;
    let cli = profile::ActiveGuard::capture(cfg, Product::Cli)?;
    let studio = profile::ActiveGuard::capture(cfg, Product::Studio)?;
    let check = || {
        // Validate both pointers even if their binding files are missing from
        // the directory listing. Check the contents of each binding once below.
        cli.previous(cfg, None)?;
        studio.previous(cfg, None)?;
        check_bindings(cfg, verify, repair)
    };
    check().map_err(|err| {
        let state = match (cli.observe(cfg, false), studio.observe(cfg, false)) {
            (Err(_), _) | (_, Err(_)) => Unknown,
            (Ok(Replaced), _) | (_, Ok(Replaced)) => Replaced,
            (Ok(Absent), Ok(Absent)) => Absent,
            (Ok(Absent), _) if cli.was_active() => Replaced,
            (_, Ok(Absent)) if studio.was_active() => Replaced,
            _ => Preserved,
        };
        events::classify_error_with_state(&err, state).into()
    })
}

fn check_bindings(cfg: &Config, verify: bool, repair: bool) -> Result<()> {
    let mut diagnostics = vec![];
    let records = profile::records(cfg, true)?;
    let mut roots = BTreeSet::from([cfg.data.clone()]);
    for r in &records {
        if let Some(root) = &r.pdk_root {
            roots.insert(root.clone());
        }
    }
    for root in roots {
        let name = store::text(&root)?;
        diagnostics.push(json!({"path":root,"noexec":root.exists() && noexec(&root)?,"spaces":name.contains(' '),"non_ascii":!name.is_ascii(),"exists":root.exists()}));
    }
    cfg.emit(
        "stage",
        json!({"component_id":"ecosup","phase":"verify","paths":diagnostics}),
    );
    ensure!(
        !noexec(&cfg.data)?,
        "noexec: select an executable local ECOS_HOME"
    );
    let mut snaps = BTreeMap::new();
    let mut checked = BTreeSet::new();
    let mut damaged = BTreeSet::new();
    let mut problems = vec![];
    let routes = Routes::local();
    for r in &records {
        if !snaps.contains_key(&r.snapshot_digest) {
            let s = routes.snapshot(cfg, &r.snapshot_digest, &r.channel)?;
            snaps.insert(r.snapshot_digest.clone(), s);
        }
        if verify || repair {
            let s = &snaps[&r.snapshot_digest];
            for (id, digest) in &r.trees {
                let c = s.components.get(id).context("unknown component")?;
                ensure!(digest == &c.tree_sha256, "profile tree mismatch");
                if checked.insert(digest.clone()) && !store::checked_tree(cfg, c).unwrap_or(false) {
                    damaged.insert(digest.clone());
                    if repair {
                        let route = if crate::downloader::cached(cfg, c)?.is_some() {
                            Routes::local()
                        } else {
                            Routes::load(cfg)?
                        };
                        install::ensure_tree(cfg, &route, id, c, None)?;
                    } else {
                        problems.push(format!("damaged tree {digest}"));
                    }
                }
            }
        }
    }
    let mut views = BTreeSet::new();
    let mut external = BTreeSet::new();
    let mut rebuilt = vec![];
    for r in &records {
        if verify || repair {
            if let Some(view) = &r.view {
                let id = view.digest()?;
                if views.insert(id.clone())
                    && (view.layers.iter().any(|l| damaged.contains(&l.tree_sha256))
                        || !view.valid(cfg).unwrap_or(false))
                {
                    if repair {
                        materialize::build(cfg, view, true)?;
                        rebuilt.push(id);
                    } else {
                        problems.push(format!("damaged view {id}"));
                    }
                }
            } else if let Some(root) = &r.pdk_root {
                if external.insert(root.clone()) {
                    materialize::verify_external(root)?;
                }
            }
        }
    }
    ensure!(
        problems.is_empty(),
        "SHA_MISMATCH: {}. Run doctor --repair",
        problems.join(", ")
    );
    for r in &records {
        exec::self_check(cfg, r, &snaps[&r.snapshot_digest]).context("SELF_CHECK_FAILED")?;
    }
    cfg.emit("complete",json!({"ok":true,"paths":diagnostics,"profiles_checked":records.len(),"repaired_trees":damaged,"rebuilt_views":rebuilt,"legacy":crate::legacy::discover()}));
    Ok(())
}
