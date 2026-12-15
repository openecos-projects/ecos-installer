use anyhow::{ensure, Result};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{
    collections::BTreeMap,
    path::{Component as Part, Path},
};

pub const CHUNK: u64 = 8 * 1024 * 1024;

#[derive(Deserialize, Debug, Clone, Serialize)]
pub struct Source {
    pub mirror_id: String,
    pub url: String,
    pub sha256: Option<String>,
    pub size: Option<u64>,
    pub strip_prefix: Option<String>,
    pub chunk_sha256s: Option<Vec<String>>,
}

#[derive(Deserialize, Serialize, Clone, Debug)]
pub struct Component {
    pub archive_name: String,
    pub archive_sha256: String,
    pub tree_sha256: String,
    pub size: u64,
    pub read_only_data: bool,
    pub unpacked_size: Option<u64>,
    #[serde(default)]
    pub chunk_size: u64,
    #[serde(default)]
    pub chunk_sha256s: Vec<String>,
    #[serde(default)]
    pub strip_prefix: String,
    #[serde(default)]
    pub dest: String,
    #[serde(default)]
    pub mirrors: Vec<Source>,
}

pub fn digest(s: &str) -> Result<()> {
    ensure!(
        s.len() == 64
            && s.bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)),
        "invalid sha256 {s}"
    );
    Ok(())
}
pub fn relative(p: &Path) -> Result<()> {
    ensure!(
        p.components()
            .all(|c| matches!(c, Part::Normal(_) | Part::CurDir)),
        "unsafe path {}",
        p.display()
    );
    Ok(())
}

impl Component {
    pub fn validate(&self) -> Result<()> {
        digest(&self.archive_sha256)?;
        digest(&self.tree_sha256)?;
        relative(Path::new(&self.strip_prefix))?;
        relative(Path::new(&self.dest))?;
        ensure!(
            self.size > 0 && !self.archive_name.contains('/') && !self.archive_name.is_empty(),
            "invalid archive"
        );
        if self.size >= CHUNK || !self.chunk_sha256s.is_empty() {
            ensure!(
                self.chunk_size == CHUNK
                    && self.chunk_sha256s.len() as u64 == self.size.div_ceil(CHUNK),
                "invalid chunk map"
            );
            for h in &self.chunk_sha256s {
                digest(h)?;
            }
        }
        Ok(())
    }
    pub fn variant(&self, s: &Source) -> Result<Self> {
        let mut c = self.clone();
        if let Some(h) = &s.sha256 {
            if h != &self.archive_sha256 {
                c.archive_sha256 = h.clone();
                c.chunk_sha256s = s.chunk_sha256s.clone().unwrap_or_default();
                // Legacy alternate archives have an independent whole-file hash only.
                if c.chunk_sha256s.is_empty() {
                    c.chunk_size = 0;
                }
            }
        }
        c.size = s.size.unwrap_or(c.size);
        c.strip_prefix = s.strip_prefix.clone().unwrap_or(c.strip_prefix);
        if c.archive_sha256 != self.archive_sha256 && c.chunk_sha256s.is_empty() {
            digest(&c.archive_sha256)?;
            relative(Path::new(&c.strip_prefix))?;
            ensure!(c.size > 0, "invalid alternate archive size");
        } else {
            c.validate()?;
        }
        Ok(c)
    }
}

#[derive(Deserialize, Debug)]
pub struct Snapshot {
    pub schema_version: u32,
    pub channel: String,
    pub release_tag: String,
    pub platform: String,
    pub compatibility: Value,
    pub suites: BTreeMap<String, Vec<String>>,
    pub components: BTreeMap<String, Component>,
    #[serde(default)]
    pub pdk_profiles: BTreeMap<String, Vec<String>>,
}
impl Snapshot {
    pub fn validate(&self) -> Result<()> {
        ensure!(
            self.schema_version == 1
                && self.platform == "linux-x86_64"
                && cfg!(all(target_os = "linux", target_arch = "x86_64")),
            "unsupported snapshot/platform"
        );
        ensure!(
            self.release_tag
                .bytes()
                .all(|x| x.is_ascii_alphanumeric() || b".-_+".contains(&x))
                && !self.release_tag.is_empty(),
            "invalid release tag"
        );
        ensure!(
            self.compatibility["pdk_schema"] == "ics55-v2",
            "required ICS55 9T"
        );
        for c in self.components.values() {
            c.validate()?;
        }
        Ok(())
    }
}
