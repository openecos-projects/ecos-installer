//! Explicit mark-and-sweep over local, content-addressed storage only.
use crate::{
    cli::Product,
    config::Config,
    contract::{self, Snapshot},
    crypto,
    profile::{self, Record},
    store,
};
use anyhow::{ensure, Context, Result};
use serde_json::{json, Value};
use std::{
    collections::{HashMap, HashSet},
    fs, io,
    os::unix::fs::MetadataExt,
    path::{Path, PathBuf},
    time::{Duration, SystemTime},
};
use walkdir::WalkDir;

type Digests = HashSet<String>;
const GRACE: Duration = Duration::from_secs(3600);

#[derive(Default)]
struct Protected {
    bindings: Digests,
    snapshots: Digests,
    trees: Digests,
    views: Digests,
    objects: Digests,
}

impl Protected {
    fn mark(&mut self, r: &Record) -> Result<()> {
        self.bindings.insert(profile::binding_id(r)?);
        self.snapshots.insert(r.snapshot_digest.clone());
        self.trees.extend(r.trees.values().cloned());
        if let Some(view) = &r.view {
            self.views.insert(view.digest()?);
            self.trees
                .extend(view.layers.iter().map(|l| l.tree_sha256.clone()));
        }
        Ok(())
    }

    fn recent(&mut self, cfg: &Config, limit: usize) -> Result<()> {
        if limit == 0 {
            return Ok(());
        }
        let mut files = Vec::new();
        for dir in ["bindings", "profiles"] {
            for path in json_files(&cfg.state.join(dir))? {
                files.push((path.metadata()?.modified()?, path));
            }
        }
        files.sort_unstable_by(|a, b| b.cmp(a));
        // A profile and a binding often contain the very same record.
        let mut recent = [Digests::new(), Digests::new()];
        for (_, path) in files {
            let r: Record = store::read(&path)?;
            let product = match r.profile.split('-').next() {
                Some("cli") => 0,
                Some("studio") => 1,
                _ => anyhow::bail!("unknown product in {}", path.display()),
            };
            let group = &mut recent[product];
            if group.len() < limit && group.insert(profile::binding_id(&r)?) {
                self.mark(&r)?;
            }
        }
        Ok(())
    }

    fn lease(&mut self, cfg: &Config, lease: &Value) -> Result<()> {
        // Exec pins a complete binding. Install/fetch leases contain the
        // planned trees directly, before a managed view has been built.
        if let Some(binding) = lease.get("binding") {
            let record: Record = if let Some(id) = binding.as_str() {
                let r = profile::binding(cfg, id)?;
                self.bindings.insert(id.to_owned());
                r
            } else {
                serde_json::from_value(binding.clone())?
            };
            self.mark(&record)?;
        } else {
            let id = lease["snapshot_digest"]
                .as_str()
                .context("missing lease snapshot")?;
            contract::digest(id)?;
            if let Some(trees) = lease["trees"].as_object() {
                for tree in trees.values() {
                    self.trees
                        .insert(tree.as_str().context("invalid leased tree")?.into());
                }
                self.snapshots.insert(id.to_owned());
            } else {
                self.mark(&profile::pinned(cfg, id)?)?;
            }
        }
        if let Some(view) = lease["view_sha256"].as_str() {
            self.views.insert(view.into());
        }
        Ok(())
    }

    fn archives(&mut self, cfg: &Config) -> Result<()> {
        for id in &self.snapshots {
            contract::digest(id)?;
            self.objects.insert(id.clone());
            let env: Value = store::read(&cfg.data.join(format!("snapshots/{id}.json")))?;
            let payload = &env["payload"];
            ensure!(
                crypto::hash(crypto::canonical(payload)?) == *id,
                "corrupt cached snapshot {id}"
            );
            let snap: Snapshot = serde_json::from_value(payload.clone())?;
            for c in snap
                .components
                .values()
                .filter(|c| self.trees.contains(&c.tree_sha256))
            {
                self.objects.insert(c.archive_sha256.clone());
                self.objects
                    .extend(c.mirrors.iter().filter_map(|m| m.sha256.clone()));
            }
        }
        Ok(())
    }
}

fn json_files(dir: &Path) -> Result<Vec<PathBuf>> {
    let mut paths = vec![];
    for entry in fs::read_dir(dir)? {
        let path = entry?.path();
        if path.extension().is_some_and(|ext| ext == "json") {
            paths.push(path);
        }
    }
    Ok(paths)
}

fn stale(metadata: &fs::Metadata, now: SystemTime) -> bool {
    metadata
        .modified()
        .ok()
        .and_then(|t| now.duration_since(t).ok())
        .is_some_and(|age| age > GRACE)
}

fn dead(lease: &Value) -> bool {
    let Some(pid) = lease["pid"]
        .as_i64()
        .and_then(|v| i32::try_from(v).ok())
        .filter(|p| *p > 0)
    else {
        return false;
    };
    // SAFETY: signal 0 probes a positive pid without delivering a signal.
    // EPERM and any other uncertain result must retain the lease.
    unsafe {
        libc::kill(pid, 0) == -1 && io::Error::last_os_error().raw_os_error() == Some(libc::ESRCH)
    }
}

#[derive(Default)]
struct Sweep {
    dry_run: bool,
    bytes: u64,
    links: HashMap<(u64, u64), u64>,
}

impl Sweep {
    fn account(&mut self, m: &fs::Metadata) {
        if m.nlink() > 1 {
            // Use the initial link count, since a real sweep unlinks one
            // directory at a time while a preview leaves all links in place.
            let remaining = self.links.entry((m.dev(), m.ino())).or_insert(m.nlink());
            *remaining -= 1;
            if *remaining != 0 {
                return;
            }
        }
        self.bytes += m.len();
    }

    fn remove(&mut self, path: &Path) -> Result<()> {
        let device = path.parent().context("store root")?.metadata()?.dev();
        for entry in WalkDir::new(path).follow_root_links(false) {
            let entry = entry?;
            let m = entry.metadata()?;
            ensure!(
                m.dev() == device,
                "refusing to cross filesystem at {}",
                entry.path().display()
            );
            if m.is_dir() {
                // Only directories need write permission to unlink their
                // contents. Never chmod hard-linked files or follow symlinks.
                if !self.dry_run {
                    store::chmod(entry.path(), 0o700)?;
                }
            } else if m.is_file() {
                self.account(&m);
            }
        }
        if !self.dry_run {
            if path.symlink_metadata()?.is_dir() {
                fs::remove_dir_all(path)?;
            } else {
                fs::remove_file(path)?;
            }
        }
        Ok(())
    }

    fn store(&mut self, dir: &Path, keep: &Digests) -> Result<usize> {
        let mut count = 0;
        for entry in fs::read_dir(dir)? {
            let entry = entry?;
            let name = entry.file_name();
            let Some(id) = name.to_str() else {
                continue;
            };
            if entry.file_type()?.is_dir() && contract::digest(id).is_ok() && !keep.contains(id) {
                self.remove(&entry.path())?;
                count += 1;
            }
        }
        Ok(count)
    }

    fn state(&mut self, cfg: &Config, keep: &Protected) -> Result<usize> {
        let mut bindings = 0;
        for (dir, protected) in [
            ("bindings", &keep.bindings),
            ("installations", &keep.snapshots),
        ] {
            for path in json_files(&cfg.state.join(dir))? {
                let Some(id) = path.file_stem().and_then(|name| name.to_str()) else {
                    continue;
                };
                // Never sweep registry.json or other non-digest state files.
                if contract::digest(id).is_ok()
                    && !protected.contains(id)
                    && path.symlink_metadata()?.is_file()
                {
                    self.remove(&path)?;
                    if dir == "bindings" {
                        bindings += 1;
                    }
                }
            }
        }
        for path in json_files(&cfg.state.join("profiles"))? {
            if path.symlink_metadata()?.is_file() {
                let r: Record = store::read(&path)?;
                if !keep.bindings.contains(&profile::binding_id(&r)?) {
                    self.remove(&path)?;
                }
            }
        }
        Ok(bindings)
    }

    fn stale_entries(&mut self, dir: &Path, now: SystemTime) -> Result<()> {
        for entry in fs::read_dir(dir)? {
            let entry = entry?;
            if stale(&entry.metadata()?, now) {
                self.remove(&entry.path())?;
            }
        }
        Ok(())
    }

    fn partials(&mut self, downloads: &Path, now: SystemTime) -> Result<usize> {
        let mut count = 0;
        for entry in fs::read_dir(downloads)? {
            let entry = entry?;
            if !entry.file_name().to_string_lossy().contains(".part") {
                continue;
            }
            let m = entry.metadata()?;
            if m.is_file() && stale(&m, now) {
                self.account(&m);
                if !self.dry_run {
                    fs::remove_file(entry.path())?;
                }
                count += 1;
            }
        }
        Ok(count)
    }
}

pub fn run(cfg: &Config, dry_run: bool, keep_recent: usize) -> Result<()> {
    let _gc = cfg.lock("gc")?;
    let _cli = cfg.lock("active-cli")?;
    let _studio = cfg.lock("active-studio")?;
    let _registry = cfg.lock("registry")?;
    let now = SystemTime::now();
    let trees = cfg.data.join("trees");
    let views = cfg.data.join("views/pdk");
    let objects = cfg.data.join("objects/sha256");
    let downloads = cfg.cache.join("downloads");
    let leases = cfg.state.join("leases");
    let staging = cfg.data.join(".staging");
    let quarantine = cfg.data.join("quarantine");
    let bindings = cfg.state.join("bindings");
    let profiles = cfg.state.join("profiles");
    let installations = cfg.state.join("installations");
    for root in [
        &trees,
        &views,
        &objects,
        &downloads,
        &leases,
        &bindings,
        &profiles,
        &installations,
        &staging,
        &quarantine,
    ] {
        if root == &quarantine && !root.try_exists()? {
            continue;
        }
        ensure!(
            root.canonicalize()? == *root,
            "redirected GC directory {}",
            root.display()
        );
    }

    let mut keep = Protected::default();
    for product in [Product::Cli, Product::Studio] {
        let ptr = profile::pointer(cfg, product)?;
        if let Some(r) = profile::record_at(cfg, &ptr)? {
            // Legacy records can serialize differently after applying defaults.
            keep.bindings
                .insert(profile::pointer_id(&ptr).context("binding")?.to_owned());
            keep.mark(&r)?;
        }
    }
    keep.recent(cfg, keep_recent)?;
    let mut expired = vec![];
    let mut unreadable = false;
    for path in json_files(&leases)? {
        // Exec may drop its lease while GC is enumerating the directory.
        let Ok(meta) = path.symlink_metadata() else {
            unreadable = true;
            continue;
        };
        if !meta.is_file() {
            unreadable = true;
            continue;
        }
        let Ok(lease) = store::read::<Value>(&path) else {
            unreadable = true;
            continue;
        };
        if stale(&meta, now) && dead(&lease) {
            expired.push(path);
        } else if keep.lease(cfg, &lease).is_err() {
            unreadable = true;
        }
    }
    let mut sweep = Sweep {
        dry_run,
        ..Default::default()
    };
    let mut result = json!({"ok":true, "dry_run":dry_run, "kept_bindings":keep.bindings.len(),
        "removed_bindings":0, "removed_trees":0, "removed_views":0, "removed_objects":0, "removed_partials":0});
    if unreadable {
        // There is no safe way to infer which digests an unreadable lease pins.
        result["skipped"] = json!("unreadable lease");
    } else {
        keep.archives(cfg)?;
        result["removed_bindings"] = json!(sweep.state(cfg, &keep)?);
        sweep.stale_entries(&staging, now)?;
        if quarantine.try_exists()? {
            sweep.stale_entries(&quarantine, now)?;
        }
        result["removed_trees"] = json!(sweep.store(&trees, &keep.trees)?);
        result["removed_views"] = json!(sweep.store(&views, &keep.views)?);
        result["removed_objects"] = json!(sweep.store(&objects, &keep.objects)?);
        result["removed_partials"] = json!(sweep.partials(&downloads, now)?);
        if !dry_run {
            for path in expired {
                fs::remove_file(path)?;
            }
        }
    }
    result["reclaimed_bytes"] = json!(sweep.bytes);
    cfg.emit("complete", result);
    Ok(())
}
