use crate::{
    config::Config,
    contract::{Component, Source, CHUNK},
    mirror::{self, Routes},
    store,
};
use anyhow::{bail, ensure, Result};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    fs::{self, File},
    io::{self, Read, Write},
    path::{Path, PathBuf},
    time::Instant,
};

struct Partial {
    path: PathBuf,
    meta: PathBuf,
    state: Value,
    offset: u64,
    chunk: Sha256,
}
impl Partial {
    fn open(cfg: &Config, c: &Component) -> Result<Self> {
        let path = cfg
            .cache
            .join(format!("downloads/{}.part", c.archive_sha256));
        let meta = path.with_extension("part.json");
        let state = json!({"archive_sha256":c.archive_sha256,"size":c.size,"content_encoding":"identity","verified_chunks":0});
        let mut part = Self {
            path,
            meta,
            state,
            offset: 0,
            chunk: Sha256::new(),
        };
        if part.path.exists() {
            let prev: Value = store::read(&part.meta).unwrap_or_default();
            if ["archive_sha256", "size", "content_encoding"]
                .iter()
                .all(|k| prev[*k] == part.state[*k])
                && part.path.metadata()?.len() <= c.size
            {
                // Rehash the prefix, including any unsaved bytes after a crash.
                let mut f = File::open(&part.path)?;
                loop {
                    let n = io::copy(&mut Read::by_ref(&mut f).take(CHUNK), &mut part.chunk)?;
                    if n == 0 {
                        break;
                    }
                    part.offset += n;
                    if part.check_chunk(c).is_err() {
                        part.offset -= n;
                        File::options()
                            .write(true)
                            .open(&part.path)?
                            .set_len(part.offset)?;
                        part.chunk = Sha256::new();
                        break;
                    }
                }
            } else {
                part.reset()?;
            }
        }
        part.save()?;
        Ok(part)
    }
    fn save(&mut self) -> Result<()> {
        self.state["downloaded_bytes"] = json!(self.offset);
        store::write(&self.meta, &self.state)
    }
    fn reset(&mut self) -> Result<()> {
        File::create(&self.path)?;
        self.offset = 0;
        self.chunk = Sha256::new();
        self.state["verified_chunks"] = json!(0);
        self.save()
    }
    fn check_chunk(&mut self, c: &Component) -> Result<()> {
        if (self.offset.is_multiple_of(CHUNK) || self.offset == c.size)
            && !c.chunk_sha256s.is_empty()
        {
            let idx = ((self.offset - 1) / CHUNK) as usize;
            ensure!(
                hex::encode(self.chunk.finalize_reset()) == c.chunk_sha256s[idx],
                "SHA_MISMATCH chunk {idx}"
            );
            self.state["verified_chunks"] = json!(idx + 1);
        }
        Ok(())
    }
    fn receive(
        &mut self,
        cfg: &Config,
        id: &str,
        c: &Component,
        s: &Source,
        mut body: impl Read,
    ) -> Result<()> {
        let start = Instant::now();
        let base = self.offset;
        let mut out = File::options().create(true).append(true).open(&self.path)?;
        let mut buf = [0; 65536];
        let mut last = 0;
        loop {
            let n = body.read(&mut buf)?;
            if n == 0 {
                break;
            }
            ensure!(
                n as u64 <= c.size - self.offset,
                "SHA_MISMATCH oversized response"
            );
            let mut bytes = &buf[..n];
            while !bytes.is_empty() {
                let take = bytes.len().min((CHUNK - self.offset % CHUNK) as usize);
                out.write_all(&bytes[..take])?;
                self.chunk.update(&bytes[..take]);
                self.offset += take as u64;
                bytes = &bytes[take..];
                self.check_chunk(c)?;
                if self.offset.is_multiple_of(CHUNK) {
                    self.save()?;
                }
            }
            let ms = start.elapsed().as_millis() as u64;
            let speed = (self.offset - base).saturating_mul(1000) / ms.max(1);
            ensure!(ms < 30000 || speed >= 16384, "low throughput");
            if ms - last >= 250 || self.offset == c.size {
                last = ms;
                cfg.emit("download_progress",json!({"component_id":id,"mirror_id":s.mirror_id,"downloaded_bytes":self.offset,"total_bytes":c.size,"resumed":base>0,"speed_bps":speed}));
            }
        }
        ensure!(self.offset == c.size, "short response");
        Ok(())
    }
    fn attempt(&mut self, cfg: &Config, id: &str, c: &Component, s: &Source) -> Result<()> {
        for _ in 0..2 {
            let mut res = mirror::get(cfg, &s.url, self.offset)?;
            let headers = res.headers();
            match res.status().as_u16() {
                200 => self.reset()?,
                206 => {
                    let expected = format!("bytes {}-{}/{}", self.offset, c.size - 1, c.size);
                    ensure!(
                        self.offset < c.size
                            && headers.get("Content-Range").is_some_and(|v| v == &expected),
                        "invalid Content-Range"
                    );
                }
                416 if self.offset > 0 => {
                    if self.offset == c.size {
                        return Ok(());
                    }
                    self.reset()?;
                    continue;
                }
                429 => {
                    let delay = headers
                        .get("Retry-After")
                        .and_then(|v| v.to_str().ok())
                        .and_then(|s| {
                            s.parse().ok().or_else(|| {
                                chrono::DateTime::parse_from_rfc2822(s).ok().map(|d| {
                                    (d.timestamp() - chrono::Utc::now().timestamp()).max(0) as u64
                                })
                            })
                        })
                        .unwrap_or(60);
                    mirror::record(cfg, &s.mirror_id, false, delay)?;
                    bail!("http_429");
                }
                403 => bail!("http_403 permission denied or URL expired"),
                404 => bail!("http_404 mirror not synchronized"),
                code => bail!("http_{code}"),
            }
            ensure!(
                headers
                    .get("Content-Encoding")
                    .is_none_or(|v| v == "identity"),
                "unsupported content encoding"
            );
            ensure!(
                !headers
                    .get("Content-Type")
                    .is_some_and(|v| v.as_bytes().starts_with(b"text/html")),
                "SHA_MISMATCH HTML"
            );
            if let Some(n) = headers.get("Content-Length") {
                ensure!(
                    n.to_str()?.parse::<u64>()? == c.size - self.offset,
                    "SHA_MISMATCH size"
                );
            }
            self.state["mirror_id"] = json!(s.mirror_id);
            self.save()?;
            return self.receive(cfg, id, c, s, res.body_mut().as_reader());
        }
        bail!("http_416")
    }
}

pub fn cached(cfg: &Config, c: &Component) -> Result<Option<Component>> {
    for v in std::iter::once(Ok(c.clone())).chain(
        c.mirrors
            .iter()
            .filter(|s| s.sha256.is_some())
            .map(|s| c.variant(s)),
    ) {
        let v = v?;
        if store::valid_archive(&store::archive(cfg, &v), &v)? {
            return Ok(Some(v));
        }
    }
    Ok(None)
}
fn publish(cfg: &Config, c: &Component, path: &Path, url: &str) -> Result<()> {
    let dest = store::archive(cfg, c);
    let dir = dest.parent().unwrap();
    let tmp = store::staging(cfg)?;
    let archive = tmp.path().join(dest.file_name().unwrap());
    fs::copy(path, &archive)?;
    ensure!(
        store::valid_archive(&archive, c)?,
        "SHA_MISMATCH staged object"
    );
    store::write(
        &tmp.path().join("meta.json"),
        &json!({"archive_sha256":c.archive_sha256,"size":c.size,"chunk_size":c.chunk_size,"chunk_sha256s":c.chunk_sha256s,"source_url":url}),
    )?;
    if dir.exists() {
        store::quarantine(cfg, dir)?;
    }
    fs::rename(tmp.path(), dir)?;
    Ok(())
}
pub fn fetch(
    cfg: &Config,
    routes: &Routes,
    id: &str,
    c: &Component,
) -> Result<(Component, String)> {
    if let Some(v) = cached(cfg, c)? {
        return Ok((v, "cache".into()));
    }
    ensure!(
        !cfg.opt.offline,
        "NETWORK_UNAVAILABLE: offline, missing {id}"
    );
    let mut last = None;
    let mut errors = Vec::new();
    for s in routes.sources(cfg, c)? {
        let v = c.variant(&s)?;
        let _guard = cfg.lock(&format!("obj-{}", v.archive_sha256))?;
        if store::valid_archive(&store::archive(cfg, &v), &v)? {
            return Ok((v, "cache".into()));
        }
        if let Some((from, reason)) = last.take() {
            cfg.emit("mirror_switch",json!({"component_id":id,"from_mirror":from,"to_mirror":s.mirror_id,"reason":reason}));
        }
        let mut part = Partial::open(cfg, &v)?;
        for attempt in 0..3 {
            let result = part.attempt(cfg, id, &v, &s).and_then(|_| {
                cfg.stage(id, "verify");
                ensure!(
                    store::valid_archive(&part.path, &v)?,
                    "SHA_MISMATCH archive"
                );
                Ok(())
            });
            match result {
                Ok(()) => {
                    publish(cfg, &v, &part.path, &s.url)?;
                    fs::remove_file(&part.path)?;
                    fs::remove_file(&part.meta)?;
                    mirror::record(cfg, &s.mirror_id, true, 0)?;
                    return Ok((v, s.url));
                }
                Err(e) => {
                    if e.downcast_ref::<io::Error>()
                        .is_some_and(|x| x.raw_os_error() == Some(libc::ENOSPC))
                    {
                        return Err(e);
                    }
                    let msg = format!("{e:#}");
                    let corrupt = msg.contains("SHA_MISMATCH");
                    if corrupt {
                        if part.path.try_exists()? {
                            fs::rename(&part.path, part.path.with_extension("bad"))?;
                        }
                        fs::remove_file(&part.meta)?;
                    } else {
                        part.save()?;
                    }
                    let permanent = corrupt
                        || msg.starts_with("http_4")
                        || msg.contains("Content-Range")
                        || msg.contains("encoding");
                    if !permanent && attempt < 2 {
                        mirror::backoff(attempt);
                        continue;
                    }
                    if msg != "http_429" {
                        mirror::record(cfg, &s.mirror_id, false, 10)?;
                    }
                    last = Some((s.mirror_id.clone(), msg.clone()));
                    errors.push(msg);
                    break;
                }
            }
        }
    }
    bail!("NETWORK_UNAVAILABLE: {id} {}", errors.join(", "))
}
