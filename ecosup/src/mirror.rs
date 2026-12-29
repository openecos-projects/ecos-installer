use crate::{
    config::Config,
    contract::{self, Component, Snapshot, Source},
    crypto, store,
};
use anyhow::{bail, ensure, Context, Result};
use serde_json::{json, Value};
use std::{fs::File, path::Path, time::Duration};
use ureq::{http::Response, Body};
use url::Url;

fn domain(host: &str, suffix: &str) -> bool {
    host == suffix || host.ends_with(&format!(".{suffix}"))
}
fn allowed(cfg: &Config, url: &Url) -> Result<()> {
    ensure!(!cfg.opt.offline, "offline");
    let host = url
        .host_str()
        .context("missing host")?
        .trim_end_matches('.');
    ensure!(
        matches!(url.scheme(), "https" | "http") && !domain(host, "api.github.com"),
        "unsupported URL"
    );
    match cfg.opt.mirror.as_str() {
        "cn" => ensure!(
            ![
                "github.com",
                "github.io",
                "githubusercontent.com",
                "githubassets.com"
            ]
            .iter()
            .any(|h| domain(host, h)),
            "GitHub forbidden in cn mode"
        ),
        "global" => ensure!(!domain(host, "cnb.cool"), "CNB forbidden in global mode"),
        "auto" => {}
        base => ensure!(
            Url::parse(base)?.origin() == url.origin(),
            "external mirror forbidden"
        ),
    }
    Ok(())
}

pub fn get(cfg: &Config, address: &str, offset: u64) -> Result<Response<Body>> {
    let mut url = Url::parse(address)?;
    for _ in 0..6 {
        allowed(cfg, &url)?;
        let mut request = cfg
            .http
            .get(url.as_str())
            .header("Accept-Encoding", "identity");
        if offset > 0 {
            request = request.header("Range", format!("bytes={offset}-"));
        }
        let res = request.call().context("NETWORK_UNAVAILABLE")?;
        if !matches!(res.status().as_u16(), 301 | 302 | 303 | 307 | 308) {
            return Ok(res);
        }
        let next = url.join(
            res.headers()
                .get("Location")
                .context("missing Location")?
                .to_str()?,
        )?;
        ensure!(
            url.scheme() != "https" || next.scheme() == "https",
            "TLS downgrade"
        );
        url = next;
    }
    bail!("too many redirects")
}

fn health(cfg: &Config) -> Result<Value> {
    let path = cfg.state.join("mirrors-health.json");
    if path.exists() {
        store::read(&path)
    } else {
        Ok(json!({}))
    }
}
pub fn record(cfg: &Config, id: &str, success: bool, delay: u64) -> Result<()> {
    let _lock = cfg.lock("mirror-health")?;
    let mut h = health(cfg)?;
    let now = chrono::Utc::now().timestamp_millis();
    let wait = delay.saturating_mul(1000).min(i64::MAX as u64) as i64;
    h[id] = if success {
        json!({"last_success":now})
    } else {
        json!({"retry_at":now.saturating_add(wait)})
    };
    store::write(&cfg.state.join("mirrors-health.json"), &h)
}

pub struct Routes(Value);
impl Routes {
    pub fn local() -> Self {
        Self(
            serde_json::from_str(include_str!("../../nix/scripts/mirrors.json"))
                .expect("invalid bundled mirror routes"),
        )
    }
    #[cfg(test)]
    pub(crate) fn with_cn_cnb_enabled() -> Self {
        let mut routes = Self::local();
        routes.0["mirrors"]["cn-cnb"]["enabled"] = json!(true);
        routes
    }
    pub fn load(cfg: &Config) -> Result<Self> {
        if cfg.opt.offline {
            return Ok(Self::local());
        }
        let bootstrap = Self::local();
        let cache = cfg.cache.join("metadata/mirrors.json");
        let env = bootstrap.metadata(cfg, "v1/mirrors.json", &cache, "mirrors", None);
        match env {
            Ok(v) => Ok(Self(v["payload"].clone())),
            Err(e) if cache.exists() => {
                let old: Value = store::read(&cache)?;
                crypto::verify(cfg, &old, "mirrors", None).context(e)?;
                Ok(Self(old["payload"].clone()))
            }
            Err(e) if format!("{e:#}").contains("SIGNATURE_INVALID") => Err(e),
            Err(_) => Ok(bootstrap),
        }
    }
    fn plane(&self, cfg: &Config, control: bool) -> Result<Vec<(String, String)>> {
        let mode = cfg.opt.mirror.as_str();
        if !matches!(mode, "auto" | "cn" | "global") {
            allowed(cfg, &Url::parse(mode)?)?;
            return Ok(vec![("custom".into(), mode.trim_end_matches('/').into())]);
        }
        let region = match mode {
            "auto"
                if std::env::var("LANG")
                    .unwrap_or_default()
                    .starts_with("zh_CN") =>
            {
                "cn"
            }
            "auto" => "global",
            other => other,
        };
        let mut out = Vec::new();
        let plane = if control {
            "control_plane"
        } else {
            "data_plane"
        };
        for area in [region, if region == "cn" { "global" } else { "cn" }] {
            let r = &self.0["regions"][area];
            let mut candidates = vec![];
            for item in r[plane].as_array().context("invalid route list")? {
                let id = item.as_str().context("mirror id")?;
                let m = &self.0["mirrors"][id];
                if m["enabled"] != true
                    || (mode == "cn" && m["region"] != "cn")
                    || (mode == "global" && m["region"] != "global" && id != "cn-oss")
                {
                    continue;
                }
                let base = m["base_url"].as_str().context("missing mirror URL")?;
                candidates.push((
                    std::cmp::Reverse(m["weight"].as_u64().unwrap_or(0)),
                    id.to_owned(),
                    base.trim_end_matches('/').to_owned(),
                ));
            }
            candidates.sort_by_key(|v| v.0);
            out.extend(candidates.into_iter().map(|(_, id, url)| (id, url)));
            if mode != "auto" || r["allow_cross_region_fallback"] == false {
                break;
            }
        }
        let mut seen = std::collections::BTreeSet::new();
        out.retain(|(id, _)| seen.insert(id.clone()));
        let history = health(cfg)?;
        let now = chrono::Utc::now().timestamp_millis();
        let candidates = out.clone();
        let retry_at = |id: &str| history[id]["retry_at"].as_i64().unwrap_or(0);
        out.retain(|(id, _)| retry_at(id) <= now);
        if out.is_empty() && !candidates.is_empty() {
            out = candidates;
            out.sort_by_key(|(id, _)| retry_at(id));
            return Ok(out);
        }
        out.sort_by_key(|(id, _)| {
            std::cmp::Reverse(history[id]["last_success"].as_i64().unwrap_or(0))
        });
        Ok(out)
    }
    pub fn sources(&self, cfg: &Config, c: &Component) -> Result<Vec<Source>> {
        let mut sources = vec![];
        for (id, base) in self.plane(cfg, false)? {
            if let Some(s) = c.mirrors.iter().find(|m| m.mirror_id == id) {
                sources.push(s.clone());
            } else {
                let path = self.0["mirrors"][&id]["object_path"]
                    .as_str()
                    .unwrap_or("v1/objects/sha256/{sha256}/{name}")
                    .replace("{sha256}", &c.archive_sha256)
                    .replace("{name}", &c.archive_name);
                sources.push(Source {
                    mirror_id: id,
                    url: format!("{base}/{path}"),
                    sha256: None,
                    size: None,
                    strip_prefix: None,
                    chunk_sha256s: None,
                });
            }
        }
        Ok(sources)
    }
    fn metadata(
        &self,
        cfg: &Config,
        path: &str,
        cache: &Path,
        kind: &str,
        channel: Option<&str>,
    ) -> Result<Value> {
        let verify = |env: &Value| -> Result<File> {
            let (digest, trust) = crypto::verify_locked(cfg, env, kind, channel)?;
            if kind == "snapshot" {
                let id = cache.file_stem().unwrap().to_str().unwrap();
                ensure!(digest == id, "SHA_MISMATCH snapshot");
            }
            Ok(trust)
        };
        if cfg.opt.offline || (kind == "snapshot" && cache.exists()) {
            let local = store::read(cache)
                .context("NETWORK_UNAVAILABLE: metadata missing")
                .and_then(|env| {
                    verify(&env)?;
                    Ok(env)
                });
            if cfg.opt.offline || local.is_ok() {
                return local;
            }
        }
        let mut last = anyhow::anyhow!("NETWORK_UNAVAILABLE: no control mirror");
        for (id, base) in self.plane(cfg, true)? {
            let result = (|| -> Result<(Value, File)> {
                let mut res = get(cfg, &format!("{base}/{path}"), 0)?;
                ensure!(
                    res.status() == 200,
                    "NETWORK_UNAVAILABLE: {id} http_{}",
                    res.status().as_u16()
                );
                let env: Value = serde_json::from_slice(
                    &res.body_mut().with_config().limit(16 << 20).read_to_vec()?,
                )
                .context("SIGNATURE_INVALID")?;
                let trust = verify(&env)?;
                Ok((env, trust))
            })();
            match result {
                Ok((v, trust)) => {
                    store::write(cache, &v)?;
                    drop(trust);
                    let _ = record(cfg, &id, true, 0);
                    return Ok(v);
                }
                Err(e) => {
                    let _ = record(cfg, &id, false, 10);
                    if !format!("{last:#}").contains("SIGNATURE_INVALID") {
                        last = e;
                    }
                }
            }
        }
        Err(last)
    }
    pub fn resolve(
        &self,
        cfg: &Config,
        channel: &str,
        tag: Option<&str>,
    ) -> Result<(String, Snapshot, Value)> {
        let name = crypto::role(channel)?;
        let cache = cfg.cache.join(format!("metadata/channels-{name}.json"));
        let env = self.metadata(
            cfg,
            &format!("v1/channels/{channel}.json"),
            &cache,
            "channel",
            Some(channel),
        )?;
        let p = &env["payload"];
        let ptr = std::iter::once(&p["latest"])
            .chain(p["history"].as_array().into_iter().flatten())
            .find(|item| tag.is_none_or(|t| item["tag"] == t))
            .context("unknown release tag")?;
        let id = ptr["snapshot_digest"].as_str().context("snapshot_digest")?;
        contract::digest(id)?;
        ensure!(
            ptr["snapshot_path"] == format!("v1/snapshots/{id}.json"),
            "snapshot path mismatch"
        );
        let snap = self.snapshot(cfg, id, channel)?;
        ensure!(snap.release_tag == ptr["tag"], "mismatched release tag");
        Ok((id.to_owned(), snap, env))
    }
    pub fn snapshot(&self, cfg: &Config, id: &str, channel: &str) -> Result<Snapshot> {
        contract::digest(id)?;
        let path = format!("snapshots/{id}.json");
        let env = self.metadata(
            cfg,
            &format!("v1/{path}"),
            &cfg.data.join(path),
            "snapshot",
            Some(channel),
        )?;
        let snap: Snapshot = serde_json::from_value(env["payload"].clone())?;
        snap.validate()?;
        Ok(snap)
    }
}
pub fn backoff(attempt: u32) {
    std::thread::sleep(Duration::from_millis(150 << attempt.min(4)));
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cli::Cli;
    use clap::Parser;
    const OSS: &str = "https://release.openecos.com";
    const CNB: &str = "https://cnb.cool/ecoslab/ecos-installer/-/releases/download";

    fn config(home: &Path, region: &str) -> Config {
        let args = Cli::parse_from([
            "ecosup",
            "--ecos-home",
            home.to_str().unwrap(),
            "--mirror",
            region,
            "install",
        ]);
        Config::new(args.global).unwrap()
    }

    #[test]
    fn bundled_cn_uses_oss_only() {
        let home = tempfile::tempdir().unwrap();
        let routes = Routes::local();
        assert_eq!(routes.0["mirrors"]["cn-cnb"]["enabled"], false);
        let cn = config(home.path(), "cn");
        for control in [true, false] {
            assert_eq!(
                routes.plane(&cn, control).unwrap(),
                [("cn-oss".into(), OSS.into())]
            );
        }
        let global = config(home.path(), "global");
        let ids: Vec<_> = routes
            .plane(&global, false)
            .unwrap()
            .into_iter()
            .map(|(id, _)| id)
            .collect();
        assert_eq!(ids, ["global-github", "cn-oss"]);
    }

    #[test]
    fn retry_earliest_expiry_only_if_every_mirror_is_cooling_down() {
        let home = tempfile::tempdir().unwrap();
        let cfg = config(home.path(), "cn");
        let routes = Routes::with_cn_cnb_enabled();
        assert_eq!(
            routes.plane(&cfg, true).unwrap(),
            [("cn-oss".into(), OSS.into())]
        );
        record(&cfg, "cn-cnb", false, 600).unwrap();
        let available = routes.plane(&cfg, false).unwrap();
        assert_eq!(available, [("cn-oss".into(), OSS.into())]);
        record(&cfg, "cn-oss", false, 60).unwrap();
        assert_eq!(
            routes.plane(&cfg, false).unwrap(),
            [("cn-oss".into(), OSS.into()), ("cn-cnb".into(), CNB.into())]
        );
    }
}
