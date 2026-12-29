use crate::{config::Config, store};
use anyhow::{bail, ensure, Context, Result};
use base64::{engine::general_purpose::STANDARD, Engine};
use chrono::{DateTime, Utc};
use ed25519_dalek::{Signature, VerifyingKey};
use serde::Deserialize;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::File,
};

pub fn hash(data: impl AsRef<[u8]>) -> String {
    hex::encode(Sha256::digest(data))
}

// v1 numbers are integers. Sort object names by UTF-16 code units (JCS).
pub fn canonical(v: &Value) -> Result<Vec<u8>> {
    fn append(out: &mut Vec<u8>, v: &Value) -> Result<()> {
        match v {
            Value::Object(map) => {
                let mut keys: Vec<_> = map.keys().collect();
                keys.sort_by(|a, b| a.encode_utf16().cmp(b.encode_utf16()));
                out.push(b'{');
                for (i, k) in keys.into_iter().enumerate() {
                    if i > 0 {
                        out.push(b',');
                    }
                    serde_json::to_writer(&mut *out, k)?;
                    out.push(b':');
                    append(out, &map[k])?;
                }
                out.push(b'}');
            }
            Value::Array(items) => {
                out.push(b'[');
                for (i, item) in items.iter().enumerate() {
                    if i > 0 {
                        out.push(b',');
                    }
                    append(out, item)?;
                }
                out.push(b']');
            }
            Value::Number(n) if n.is_f64() => bail!("non-integer number in v1 manifest"),
            _ => serde_json::to_writer(out, v)?,
        }
        Ok(())
    }
    let mut bytes = Vec::new();
    append(&mut bytes, v)?;
    Ok(bytes)
}
pub fn role(channel: &str) -> Result<&'static str> {
    match channel {
        "stable" | "alpha" => Ok("stable"),
        "nightly" => Ok("nightly"),
        _ => bail!("invalid channel"),
    }
}

#[derive(Deserialize)]
struct Public {
    role: String,
    #[serde(alias = "public", alias = "key", alias = "public_key_base64")]
    public_key: String,
}
#[derive(Deserialize)]
struct Root {
    #[serde(default)]
    version: u64,
    keys: BTreeMap<String, Public>,
    #[serde(default)]
    revoked_key_ids: BTreeSet<String>,
    expires_at: Option<DateTime<Utc>>,
}
fn decode(s: &str) -> Result<VerifyingKey> {
    let bytes = if s.len() == 64 {
        hex::decode(s)?
    } else {
        STANDARD.decode(s)?
    };
    Ok(VerifyingKey::try_from(bytes.as_slice())?)
}
impl Root {
    fn check(&self, env: &Value, expected: &str, bytes: &[u8]) -> Result<()> {
        let mut unique = BTreeSet::new();
        for k in self.keys.values() {
            ensure!(
                unique.insert(decode(&k.public_key)?.to_bytes()),
                "duplicate role key"
            );
        }
        for sig in env["signatures"].as_array().context("signatures missing")? {
            let Some(id) = sig["key_id"].as_str() else {
                continue;
            };
            let Some(key) = self.keys.get(id) else {
                continue;
            };
            if self.revoked_key_ids.contains(id)
                || sig["alg"] != "ed25519"
                || key.role != expected
                || sig["role"] != expected
            {
                continue;
            }
            let Some(signature) = sig["sig"]
                .as_str()
                .and_then(|s| STANDARD.decode(s).ok())
                .and_then(|s| Signature::from_slice(&s).ok())
            else {
                continue;
            };
            if decode(&key.public_key)?
                .verify_strict(bytes, &signature)
                .is_ok()
            {
                return Ok(());
            }
        }
        bail!("missing valid {expected} signature")
    }
}

pub fn verify(cfg: &Config, env: &Value, kind: &str, channel: Option<&str>) -> Result<String> {
    Ok(verify_locked(cfg, env, kind, channel)?.0)
}

/// Keep the trust state stable until the caller finishes publishing verified data.
pub fn verify_locked(
    cfg: &Config,
    env: &Value,
    kind: &str,
    channel: Option<&str>,
) -> Result<(String, File)> {
    verify_inner(cfg, env, kind, channel).context("SIGNATURE_INVALID")
}

fn verify_inner(
    cfg: &Config,
    env: &Value,
    kind: &str,
    channel: Option<&str>,
) -> Result<(String, File)> {
    ensure!(
        env["schema_version"] == 1 && env["kind"] == kind,
        "wrong envelope kind/version"
    );
    let payload = &env["payload"];
    let expected = match kind {
        "channel" | "snapshot" => {
            let expected = role(payload["channel"].as_str().context("channel")?)?;
            if let Some(ch) = channel {
                ensure!(expected == role(ch)?, "channel mismatch");
            }
            expected
        }
        "mirrors" | "root" => kind,
        _ => bail!("unknown envelope kind"),
    };
    if kind == "snapshot" {
        ensure!(
            payload["components"].is_object() && payload["release_tag"].is_string(),
            "invalid snapshot payload"
        );
    }
    if let Some(t) = payload.get("published_at") {
        let published: DateTime<Utc> = serde_json::from_value(t.clone())?;
        ensure!(
            published <= Utc::now() + chrono::Duration::minutes(5),
            "future metadata"
        );
    }
    let bytes = canonical(payload)?;
    let digest = hash(&bytes);
    let bootstrap: Value = match &cfg.opt.trust_root {
        Some(p) => store::read(p)?,
        None => serde_json::from_str(
            option_env!("ECOSUP_TRUST_ROOT_JSON").unwrap_or(include_str!("../bootstrap-root.json")),
        )?,
    };
    let domain = hash(canonical(&bootstrap)?);
    let dir = cfg.state.join("trust").join(&domain);
    let guard = cfg.lock(&format!("trust-{domain}"))?;
    let root_path = dir.join("root.json");
    let root: Root = if root_path.try_exists()? {
        store::read(&root_path)?
    } else {
        serde_json::from_value(bootstrap)?
    };
    root.check(env, expected, &bytes)?;
    if kind != "root" {
        ensure!(
            root.expires_at.is_none_or(|t| t > Utc::now()),
            "expired trust root"
        );
    }
    if kind != "snapshot" || payload.get("expires_at").is_some() {
        let expires: DateTime<Utc> = serde_json::from_value(payload["expires_at"].clone())?;
        ensure!(expires > Utc::now(), "expired {kind}");
    }
    if kind == "root" {
        let new: Root = serde_json::from_value(payload.clone())?;
        ensure!(
            new.version == root.version.checked_add(1).context("root version")?
                && new.revoked_key_ids.is_superset(&root.revoked_key_ids),
            "invalid root rotation"
        );
        new.check(env, "root", &bytes)?;
        store::write(&root_path, payload)?;
    } else if kind != "snapshot" {
        if kind == "channel" {
            let minimum = payload["min_ecosup_version"]
                .as_str()
                .context("min_ecosup_version")?;
            ensure!(
                semver::Version::parse(env!("CARGO_PKG_VERSION"))?
                    >= semver::Version::parse(minimum)?,
                "upgrade ecosup to {minimum}"
            );
            ensure!(payload["latest"].is_object(), "missing latest");
        } else {
            ensure!(
                payload["regions"].is_object() && payload["mirrors"].is_object(),
                "invalid mirror routes"
            );
        }
        let version = payload["version"].as_u64().context("version")?;
        ensure!(version > 0, "zero metadata version");
        let path = dir.join(format!("{expected}.json"));
        if path.try_exists()? {
            let old: Value = store::read(&path)?;
            let prev = old["version"].as_u64().context("invalid trust state")?;
            ensure!(
                version > prev || (version == prev && old["digest"] == digest),
                "rollback or conflicting {expected} version"
            );
            if version == prev {
                return Ok((digest, guard));
            }
        }
        store::write(&path, &json!({"version":version,"digest":digest}))?;
    }
    Ok((digest, guard))
}
