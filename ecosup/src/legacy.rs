use crate::{
    config::{xdg, Config},
    profile, store,
};
use anyhow::Result;
use serde_json::{json, Value};
use std::{collections::HashSet, os::unix::fs::MetadataExt};
pub fn discover() -> Vec<Value> {
    let mut found = vec![];
    for path in [
        xdg("XDG_CONFIG_HOME", ".config").join("ecc/ecc-receipt.json"),
        xdg("XDG_DATA_HOME", ".local/share").join("ecc"),
        xdg("XDG_DATA_HOME", ".local/share").join("ecos-studio"),
    ] {
        if path.exists() {
            let receipt = if path.is_file() {
                store::read::<Value>(&path).ok()
            } else {
                None
            };
            found.push(
                json!({"path":path,"receipt":receipt,"ownership":"imported","verified":false}),
            );
        }
    }
    found
}
pub fn registry(cfg: &Config) -> Result<Value> {
    let p = cfg.state.join("installations/registry.json");
    if p.exists() {
        store::read(&p)
    } else {
        Ok(json!({"entries":{}}))
    }
}
pub fn list(cfg: &Config, all: bool) -> Result<()> {
    let mut inodes = HashSet::new();
    let mut bytes = 0;
    for e in walkdir::WalkDir::new(&cfg.data) {
        let m = e?.metadata()?;
        if inodes.insert((m.dev(), m.ino())) {
            bytes += m.blocks() * 512;
        }
    }
    let records = profile::records(cfg, all)?;
    let snapshots: std::collections::BTreeSet<_> =
        records.iter().map(|r| &r.snapshot_digest).collect();
    cfg.emit("complete",json!({"ok":true,"profiles":records,"snapshots":snapshots,"disk_bytes":bytes,"registry":registry(cfg)?,"legacy":discover()}));
    Ok(())
}
