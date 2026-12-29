use crate::{cli::Global, events, store};
use anyhow::{ensure, Result};
use serde_json::{json, Value};
use std::{
    env,
    fs::{self, File},
    path::{Path, PathBuf},
    time::Duration,
};
use ureq::Agent;

pub struct Config {
    pub opt: Global,
    pub data: PathBuf,
    pub state: PathBuf,
    pub cache: PathBuf,
    pub http: Agent,
}
pub fn xdg(key: &str, default: &str) -> PathBuf {
    env::var_os(key)
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
        .unwrap_or_else(|| PathBuf::from(env::var_os("HOME").unwrap_or_default()).join(default))
}
pub fn persistent(path: &Path) -> Result<()> {
    ensure!(
        !path
            .components()
            .any(|x| x.as_os_str().as_encoded_bytes().starts_with(b".mount_")),
        "temporary AppImage mount cannot be persisted"
    );
    Ok(())
}
impl Config {
    pub fn new(opt: Global) -> Result<Self> {
        let root = |kind: &str, default: &str| match &opt.ecos_home {
            Some(home) => home.join(kind),
            None => xdg(&format!("XDG_{}_HOME", kind.to_uppercase()), default).join("ecos"),
        };
        ensure!(
            opt.ecos_home.is_some() || env::var_os("HOME").is_some(),
            "set HOME or ECOS_HOME"
        );
        let data = root("data", ".local/share");
        let state = root("state", ".local/state");
        let cache = root("cache", ".cache");
        for (dir, sub) in [
            (
                &data,
                &[
                    ".staging",
                    "trees",
                    "views/pdk",
                    "views/runtime",
                    "objects/sha256",
                    "snapshots",
                ][..],
            ),
            (
                &state,
                &[
                    "locks",
                    "leases",
                    "active",
                    "installations",
                    "profiles",
                    "bindings",
                    "trust",
                ][..],
            ),
            (&cache, &["downloads", "metadata"][..]),
        ] {
            persistent(dir)?;
            for name in sub {
                fs::create_dir_all(dir.join(name))?;
            }
            persistent(&dir.canonicalize()?)?;
        }
        let timeout = Some(Duration::from_secs(20));
        let http = Agent::config_builder()
            .max_redirects(0)
            .http_status_as_error(false)
            .timeout_connect(timeout)
            .timeout_resolve(timeout)
            .timeout_recv_response(timeout)
            .timeout_per_read(timeout)
            .timeout_per_write(timeout)
            .build()
            .into();
        Ok(Self {
            opt,
            data: data.canonicalize()?,
            state: state.canonicalize()?,
            cache: cache.canonicalize()?,
            http,
        })
    }
    pub fn emit(&self, name: &str, v: Value) {
        events::emit(self.opt.json, name, v)
    }
    pub fn stage(&self, id: &str, phase: &str) {
        self.emit("stage", json!({"component_id":id,"phase":phase}))
    }
    fn lock_file(&self, key: &str) -> Result<File> {
        Ok(File::options()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .open(self.state.join(format!("locks/{key}.lock")))?)
    }
    pub fn use_store(&self) -> Result<File> {
        let f = self.lock_file("gc")?;
        fs2::FileExt::lock_shared(&f)?;
        Ok(f)
    }
    pub fn lock(&self, key: &str) -> Result<File> {
        let f = self.lock_file(key)?;
        fs2::FileExt::lock_exclusive(&f)?;
        Ok(f)
    }
    pub fn lease(&self, value: Value) -> Result<tempfile::TempPath> {
        let f = tempfile::Builder::new()
            .prefix(&format!("{}-", std::process::id()))
            .suffix(".json")
            .tempfile_in(self.state.join("leases"))?
            .into_temp_path();
        store::write(&f, &value)?;
        Ok(f)
    }
}
