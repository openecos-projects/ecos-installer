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
    active_checked(cfg, product, None)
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
pub fn pin_error<T>(
    cfg: &Config,
    product: Product,
    before: &Option<Value>,
    err: anyhow::Error,
) -> Result<T> {
    let after = pointer(cfg, product)?;
    let state = events::resolve_previous_active_state(
        before.as_ref().and_then(|p| p["binding"].as_str()),
        Ok(after.as_ref().and_then(|p| p["binding"].as_str())),
        false,
    );
    Err(events::classify_error_with_state(&err, state).into())
}

pub fn active_checked(
    cfg: &Config,
    product: Product,
    expected: Option<&str>,
) -> Result<Option<Record>> {
    let ptr = pointer(cfg, product)?;
    if let Some(expected) = expected {
        let current = ptr.as_ref().and_then(|p| p["binding"].as_str());
        if current != Some(expected) {
            return pin_error(
                cfg,
                product,
                &ptr,
                anyhow::anyhow!(
                    "BINDING_MISMATCH expected {expected}, got {}",
                    current.unwrap_or("no active profile")
                ),
            );
        }
    }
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
            records.push(store::read(&path)?);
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

pub fn register(cfg: &Config, record: Value) -> Result<()> {
    let _guard = cfg.lock("registry")?;
    let path = cfg.state.join("installations/registry.json");
    let mut reg: Value = if path.try_exists()? {
        store::read(&path)?
    } else {
        json!({"schema_version":1,"entries":{}})
    };
    let id = crypto::hash(crypto::canonical(&record)?);
    reg["entries"][id] = record;
    store::write(&path, &reg)
}
pub fn binding_id(r: &Record) -> Result<String> {
    Ok(crypto::hash(serde_json::to_vec(r)?))
}

pub fn activate_unlocked(cfg: &Config, product: Product, r: &Record) -> Result<()> {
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

pub fn activate(cfg: &Config, product: Product, r: &Record, expected: Option<&str>) -> Result<()> {
    let _guard = cfg.lock(&format!("active-{}", product.name()))?;
    // Downloads and self-checks can race another activation.
    if expected.is_some() {
        active_checked(cfg, product, expected)?;
    }
    activate_unlocked(cfg, product, r)
}
