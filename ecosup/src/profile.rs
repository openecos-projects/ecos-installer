use crate::{cli::Product, config::Config, contract, crypto, events, materialize::View, store};
use anyhow::{ensure, Context, Result};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    fs,
    path::{Path, PathBuf},
};

#[derive(Serialize, Deserialize, Debug, Clone)]
pub struct Record {
    pub profile: String,
    pub snapshot_digest: String,
    pub channel: String,
    pub release_tag: String,
    pub ecc_only: bool,
    #[serde(default)]
    pub with_agent: bool,
    #[serde(default)]
    pub with_cpu_sim: bool,
    pub pdk_profile: Option<String>,
    pub ccs: Vec<String>,
    pub pdk_root: Option<PathBuf>,
    pub ownership: String,
    pub view: Option<View>,
    pub trees: BTreeMap<String, String>,
    pub env: BTreeMap<String, String>,
}
pub const ECC_PATHS: &[&str] = &["ecc/ecc", "ecc", "bin/ecc"];

fn riscv_prefix(bin: &Path) -> Result<String> {
    let mut prefixes = Vec::new();
    if bin.try_exists()? {
        for entry in fs::read_dir(bin)? {
            let entry = entry?;
            let name = entry.file_name();
            if let Some(name) = name.to_str() {
                if name.starts_with("riscv") && name.ends_with("-gcc") && entry.path().is_file() {
                    prefixes.push(name.trim_end_matches("gcc").to_owned());
                }
            }
        }
    }
    Ok(prefixes
        .into_iter()
        .min()
        .unwrap_or_else(|| "riscv64-unknown-elf-".into()))
}

impl Record {
    pub fn executable(&self, cfg: &Config, id: &str, paths: &[&str]) -> Result<PathBuf> {
        let digest = self
            .trees
            .get(id)
            .with_context(|| format!("missing {id}"))?;
        let root = cfg.data.join("trees").join(digest);
        paths
            .iter()
            .map(|path| root.join(path))
            .find(|path| path.is_file())
            .with_context(|| format!("missing {id} executable"))
    }
    pub fn bind(&mut self, cfg: &Config) -> Result<()> {
        self.env.clear();
        self.env
            .insert("ECOS_SNAPSHOT_DIGEST".into(), self.snapshot_digest.clone());
        self.env.insert("ECOS_PROFILE".into(), self.profile.clone());
        let trees = cfg.data.join("trees");
        for (id, var) in [
            ("riscv-toolchain", "RISCV"),
            ("riscv-toolchain", "RISCV_TOOLCHAIN"),
            ("ecc-fe-soc-ysyx-am", "ECOS_FE_SOC_ROOT"),
            ("ecc-fe", "ECOS_FE_COMPILER_ROOT"),
            ("ecc-fe", "CHIPCOMPILER_ECC_FE_ROOT"),
            ("ecc-placeopt", "CHIPCOMPILER_ECC_PLACEOPT_ROOT"),
            ("ecc-sizer", "CHIPCOMPILER_ECC_SIZER_ROOT"),
            ("yosys", "CHIPCOMPILER_OSS_CAD_DIR"),
            ("kepler-formal", "CHIPCOMPILER_KEPLER_FORMAL_ROOT"),
        ] {
            if let Some(digest) = self.trees.get(id) {
                self.env
                    .insert(var.into(), store::text(&trees.join(digest))?.into());
            }
        }
        if let Some(id) = self.trees.get("verilator") {
            let root = trees.join(id).join("share/verilator");
            if root.is_dir() {
                self.env
                    .insert("VERILATOR_ROOT".into(), store::text(&root)?.into());
            }
        }
        if let Some(id) = self.trees.get("riscv-toolchain") {
            self.env.insert(
                "RISCV_PREFIX".into(),
                riscv_prefix(&trees.join(id).join("bin"))?,
            );
        }
        let resources = [
            "ecc-fe-cpu-rtl",
            "ecc-fe-soc-ysyx-am",
            "ecc-fe-difftest-ref",
            "ecc-fe-examples",
        ]
        .into_iter()
        .filter_map(|id| self.trees.get(id))
        .map(|digest| trees.join(digest))
        .collect::<Vec<_>>();
        if !resources.is_empty() {
            let roots = std::env::join_paths(resources)?;
            self.env.insert(
                "ECOS_FE_RESOURCE_ROOTS".into(),
                roots
                    .into_string()
                    .ok()
                    .context("non UTF-8 resource path")?,
            );
        }
        for (id, var, paths) in [
            ("ecc", "ECOS_ECC_BIN", ECC_PATHS),
            ("ecc-fe", "ECOS_FE_CLI", &["bin/ecc-fe", "ecc-fe"][..]),
            ("slang", "ECOS_SLANG", &["bin/slang", "slang"][..]),
            (
                "verilator",
                "ECOS_VERILATOR",
                &["bin/verilator", "verilator"][..],
            ),
            (
                "ecos-agent",
                "ECOS_AGENT_BIN",
                &["ecos-agent", "bin/ecos-agent"][..],
            ),
        ] {
            if self.trees.contains_key(id) {
                let exe = self.executable(cfg, id, paths)?;
                self.env.insert(var.into(), store::text(&exe)?.into());
            }
        }
        if let Some(root) = &self.pdk_root {
            for var in ["ECC_PDK_ROOT", "CHIPCOMPILER_ICS55_PDK_ROOT"] {
                self.env.insert(var.into(), store::text(root)?.into());
            }
        }
        Ok(())
    }
    pub fn result(&self) -> Result<Value> {
        let mut v = serde_json::to_value(self)?;
        v["binding"] = json!(binding_id(self)?);
        v["ok"] = json!(true);
        Ok(v)
    }
}
pub fn active(cfg: &Config, product: Product) -> Result<Option<Record>> {
    record_at(cfg, &pointer(cfg, product)?)
}

pub fn pointer(cfg: &Config, product: Product) -> Result<Option<Value>> {
    let path = cfg.state.join(format!("active/{}.json", product.name()));
    if !path.try_exists()? {
        return Ok(None);
    }
    let ptr: Value = store::read(&path)?;
    contract::digest(ptr["binding"].as_str().context("binding")?)?;
    Ok(Some(ptr))
}

// Compare the actual pointer on both sides of the failed pin check. At commit
// time this is the binding under the activation lock, even after a concurrent upgrade.
fn pin_error<T>(
    cfg: &Config,
    product: Product,
    before: &Option<Value>,
    err: anyhow::Error,
) -> Result<T> {
    let after = pointer(cfg, product)?;
    let state =
        events::resolve_previous_active_state(pointer_id(before), Ok(pointer_id(&after)), false);
    Err(events::classify_error_with_state(&err, state).into())
}

pub fn pointer_id(ptr: &Option<Value>) -> Option<&str> {
    ptr.as_ref().and_then(|p| p["binding"].as_str())
}

fn check_pin(
    cfg: &Config,
    product: Product,
    ptr: &Option<Value>,
    expected: Option<&str>,
) -> Result<()> {
    if let Some(expected) = expected {
        let current = pointer_id(ptr);
        if current != Some(expected) {
            return pin_error(
                cfg,
                product,
                ptr,
                anyhow::anyhow!(
                    "BINDING_MISMATCH expected {expected}, got {}",
                    current.unwrap_or("no active profile")
                ),
            );
        }
    }
    Ok(())
}

pub fn record_at(cfg: &Config, ptr: &Option<Value>) -> Result<Option<Record>> {
    let Some(pointer) = ptr else {
        return Ok(None);
    };
    let id = pointer["binding"].as_str().context("binding")?;
    let record = binding(cfg, id)?;
    ensure!(
        pointer["snapshot_digest"] == record.snapshot_digest
            && pointer["profile"] == record.profile,
        "corrupt active binding"
    );
    Ok(Some(record))
}
pub fn binding(cfg: &Config, id: &str) -> Result<Record> {
    contract::digest(id)?;
    // Pre-Agent records omit fields that are defaulted on deserialization.
    let bytes = fs::read(cfg.state.join(format!("bindings/{id}.json")))?;
    ensure!(crypto::hash(&bytes) == id, "corrupt binding {id}");
    Ok(serde_json::from_slice(&bytes)?)
}

pub fn records(cfg: &Config, all: bool) -> Result<Vec<Record>> {
    let mut records = vec![];
    for entry in fs::read_dir(cfg.state.join(if all { "bindings" } else { "profiles" }))? {
        let path = entry?.path();
        if path.extension().is_some_and(|s| s == "json") {
            records.push(if all {
                let id = path
                    .file_stem()
                    .and_then(|s| s.to_str())
                    .context("binding filename")?;
                binding(cfg, id)?
            } else {
                store::read(&path)?
            });
        }
    }
    Ok(records)
}
pub fn pinned(cfg: &Config, id: &str) -> Result<Record> {
    contract::digest(id)?;
    for p in [Product::Cli, Product::Studio] {
        if let Some(r) = active(cfg, p)? {
            if r.snapshot_digest == id {
                return Ok(r);
            }
        }
    }
    let path = cfg.state.join(format!("installations/{id}.json"));
    store::read(&path).context("snapshot has not been installed")
}

pub fn is_external_ownership(ownership: &str) -> bool {
    matches!(ownership, "imported" | "shared-readonly")
}

pub fn is_pdk_import_entry(entry: &Value) -> bool {
    let Some(obj) = entry.as_object() else {
        return false;
    };
    let is_import = obj.get("kind").and_then(Value::as_str) == Some("pdk_import")
        || (obj.get("kind").is_none() && obj.get("snapshot_digest").is_none());
    is_import
        && obj
            .get("ownership")
            .and_then(Value::as_str)
            .is_some_and(is_external_ownership)
        && obj
            .get("pdk_root")
            .and_then(Value::as_str)
            .is_some_and(|s| !s.is_empty())
}

fn load_registry_unlocked(cfg: &Config) -> Result<Value> {
    let path = cfg.state.join("installations/registry.json");
    if !path.try_exists()? {
        return Ok(json!({"schema_version": 1, "entries": {}}));
    }
    let reg: Value = store::read(&path)
        .with_context(|| format!("corrupt installation registry {}", path.display()))?;
    ensure!(
        reg.as_object()
            .and_then(|obj| obj.get("entries"))
            .and_then(Value::as_object)
            .is_some(),
        "corrupt installation registry {}: expected JSON object with 'entries' map",
        path.display()
    );
    Ok(reg)
}

pub fn read_registry(cfg: &Config) -> Result<Value> {
    let _guard = cfg.lock("registry")?;
    load_registry_unlocked(cfg)
}

pub fn register(cfg: &Config, record: Value) -> Result<()> {
    let _guard = cfg.lock("registry")?;
    let path = cfg.state.join("installations/registry.json");
    let mut reg = load_registry_unlocked(cfg)?;
    let id = crypto::hash(crypto::canonical(&record)?);
    let entries = reg
        .get_mut("entries")
        .and_then(Value::as_object_mut)
        .with_context(|| format!("corrupt installation registry {}", path.display()))?;
    entries.insert(id, record);
    store::write(&path, &reg)
}

pub fn register_pdk_import(cfg: &Config, root: &Path, ownership: &str) -> Result<Value> {
    ensure!(
        is_external_ownership(ownership),
        "invalid external PDK ownership {ownership}"
    );
    let root_str = store::text(root)?;
    let entry = json!({
        "ok": true,
        "kind": "pdk_import",
        "pdk_root": root_str,
        "ownership": ownership,
        "updated_at": chrono::Utc::now(),
    });
    let _guard = cfg.lock("registry")?;
    let path = cfg.state.join("installations/registry.json");
    let mut reg = load_registry_unlocked(cfg)?;
    let id = crypto::hash(crypto::canonical(&entry)?);
    let entries = reg
        .get_mut("entries")
        .and_then(Value::as_object_mut)
        .with_context(|| format!("corrupt installation registry {}", path.display()))?;
    // Replace prior import registrations for the same canonical root to bound registry growth.
    entries.retain(|_, v| {
        !(is_pdk_import_entry(v) && v.get("pdk_root").and_then(Value::as_str) == Some(root_str))
    });
    entries.insert(id, entry.clone());
    store::write(&path, &reg)?;
    Ok(entry)
}
pub fn binding_id(r: &Record) -> Result<String> {
    Ok(crypto::hash(serde_json::to_vec(r)?))
}

fn activate_unlocked(cfg: &Config, product: Product, r: &Record) -> Result<()> {
    let id = binding_id(r)?;
    cfg.stage("ecc", "activate");
    store::write(&cfg.state.join(format!("bindings/{id}.json")), r)?;
    store::write(&cfg.state.join(format!("profiles/{}.json", r.profile)), r)?;
    store::write(
        &cfg.state
            .join(format!("installations/{}.json", r.snapshot_digest)),
        r,
    )?;
    register(cfg, r.result()?)?;
    // A single rename commits the active environment, including its exact PDK selection.
    store::write(
        &cfg.state.join(format!("active/{}.json", product.name())),
        &json!({
            "profile":r.profile,"snapshot_digest":r.snapshot_digest,"binding":id,"updated_at":chrono::Utc::now()
        }),
    )
}

// Remember the exact pointer, including legacy binding hashes. The activation
// lock is held only during commit or recovery, never while fetching or probing.
pub struct ActiveGuard {
    product: Product,
    before: Option<Value>,
    channel: Option<Value>,
    committed: Option<String>,
}

impl ActiveGuard {
    pub fn capture(cfg: &Config, product: Product) -> Result<Self> {
        Ok(Self {
            product,
            before: pointer(cfg, product)?,
            channel: None,
            committed: None,
        })
    }

    pub fn was_active(&self) -> bool {
        self.before.is_some()
    }

    pub fn previous(&self, cfg: &Config, expected: Option<&str>) -> Result<Option<Record>> {
        check_pin(cfg, self.product, &self.before, expected)?;
        record_at(cfg, &self.before)
    }

    pub fn pin_channel(&mut self, channel: Value) {
        self.channel = Some(channel);
    }

    pub fn activate(&mut self, cfg: &Config, r: &Record, expected: Option<&str>) -> Result<()> {
        let _lock = cfg.lock(&format!("active-{}", self.product.name()))?;
        if expected.is_some() {
            let current = pointer(cfg, self.product)?;
            check_pin(cfg, self.product, &current, expected)?;
            record_at(cfg, &current)?;
        }
        // A newer channel may have been verified while we fetched or probed.
        // Recheck our original envelope and hold the trust lock through the rename.
        let _trust = self
            .channel
            .as_ref()
            .map(|env| crypto::verify_locked(cfg, env, "channel", Some(&r.channel)))
            .transpose()?;
        let id = binding_id(r)?;
        activate_unlocked(cfg, self.product, r)?;
        self.committed = Some(id);
        Ok(())
    }

    fn restore(&self, cfg: &Config, id: &str) -> Result<()> {
        let old = record_at(cfg, &self.before)?.context("missing previous binding")?;
        if binding_id(&old)? == id {
            activate_unlocked(cfg, self.product, &old)
        } else {
            // Preserve the original hash of a pre-Agent binding.
            store::write(
                &cfg.state
                    .join(format!("active/{}.json", self.product.name())),
                &self.before,
            )
        }
    }

    pub fn observe(&self, cfg: &Config, mutating: bool) -> Result<events::PreviousActiveState> {
        let _lock = mutating
            .then(|| cfg.lock(&format!("active-{}", self.product.name())))
            .transpose()?;
        let before = pointer_id(&self.before);
        let mut after = pointer(cfg, self.product);
        let mut restored = false;
        if let Some(id) = before.filter(|_| mutating) {
            // Another install can use the same snapshot and profile with a
            // different PDK. Only restore our exact commit or a broken pointer.
            let drift = match &after {
                Ok(ptr) if ptr.is_some() && record_at(cfg, ptr).is_ok() => {
                    pointer_id(ptr) != before && pointer_id(ptr) == self.committed.as_deref()
                }
                _ => true,
            };
            if drift {
                self.restore(cfg, id)?;
                after = pointer(cfg, self.product);
                restored = true;
            }
        }
        Ok(events::resolve_previous_active_state(
            before,
            Ok(pointer_id(&after?)),
            restored,
        ))
    }
}

pub fn guarded(
    cfg: &Config,
    product: Product,
    mutating: bool,
    operation: impl FnOnce(&mut ActiveGuard) -> Result<()>,
) -> Result<()> {
    let mut guard = ActiveGuard::capture(cfg, product)?;
    operation(&mut guard).map_err(|err| {
        // Pin failures already compared pointers under the relevant lock.
        if err.is::<events::InstallerError>() {
            return err;
        }
        let state = guard
            .observe(cfg, mutating)
            .unwrap_or(events::PreviousActiveState::Unknown);
        events::classify_error_with_state(&err, state).into()
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{cli::Cli, events::PreviousActiveState};
    use clap::Parser;

    #[test]
    fn rollback_requires_lock_and_never_overwrites_a_concurrent_binding() -> Result<()> {
        let home = tempfile::tempdir()?;
        let args = Cli::parse_from([
            "ecosup",
            "--ecos-home",
            home.path().to_str().unwrap(),
            "install",
        ]);
        let cfg = Config::new(args.global)?;
        let old: Record = serde_json::from_value(json!({
            "profile":"cli-stable", "channel":"alpha", "release_tag":"v1",
            "snapshot_digest":crypto::hash("snapshot"), "ecc_only":false,
            "ownership":"managed","ccs":[],"trees":{},"env":{},"pdk_profile":"lite"
        }))?;
        let mut ours = old.clone();
        ours.pdk_profile = Some("standard".into());
        let mut other = old.clone();
        other.pdk_profile = Some("full".into());
        let product = Product::Cli;
        activate_unlocked(&cfg, product, &old)?;
        let active = cfg.state.join("active/cli.json");
        for expected in [PreviousActiveState::Restored, PreviousActiveState::Replaced] {
            let err = guarded(&cfg, product, true, |guard| {
                guard.activate(&cfg, &ours, None)?;
                if expected == PreviousActiveState::Replaced {
                    activate_unlocked(&cfg, product, &other)?;
                }
                anyhow::bail!("after commit")
            })
            .unwrap_err();
            assert_eq!(
                events::classify_error(&err).previous_active_state(),
                expected
            );
            let current = if expected == PreviousActiveState::Restored {
                &old
            } else {
                &other
            };
            assert_eq!(
                pointer_id(&pointer(&cfg, product)?),
                Some(binding_id(current)?.as_str())
            );
        }
        let err = guarded(&cfg, product, true, |_| {
            fs::write(&active, "{")?;
            anyhow::bail!("broken pointer")
        })
        .unwrap_err();
        assert_eq!(
            events::classify_error(&err).previous_active_state(),
            PreviousActiveState::Restored
        );
        let lock = cfg.state.join("locks/active-cli.lock");
        fs::remove_file(&lock)?;
        fs::create_dir(lock)?;
        let err = guarded(&cfg, product, true, |_| {
            fs::remove_file(&active)?;
            anyhow::bail!("cannot lock")
        })
        .unwrap_err();
        assert_eq!(
            events::classify_error(&err).previous_active_state(),
            PreviousActiveState::Unknown
        );
        assert!(!active.exists());
        Ok(())
    }
}
