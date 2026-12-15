use crate::{
    config::Config,
    contract::{self, Component},
    crypto,
};
use anyhow::{bail, ensure, Context, Result};
use serde::{de::DeserializeOwned, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    fs::{self, File, Permissions},
    io::{self, Read},
    os::unix::fs::{symlink, PermissionsExt},
    path::{Path, PathBuf},
};
use tempfile::{NamedTempFile, TempDir};
use walkdir::WalkDir;

pub const COMPLETE: &str = ".ecos-complete.json";
pub const VIEW: &str = ".ecos-view.json";

pub fn read<T: DeserializeOwned>(path: &Path) -> Result<T> {
    serde_json::from_reader(File::open(path).with_context(|| path.display().to_string())?)
        .with_context(|| path.display().to_string())
}
pub fn write(path: &Path, value: &impl Serialize) -> Result<()> {
    let dir = path.parent().context("invalid file path")?;
    fs::create_dir_all(dir)?;
    let mut f = NamedTempFile::new_in(dir)?;
    serde_json::to_writer(&mut f, value)?;
    f.as_file().sync_all()?;
    f.persist(path)?;
    Ok(())
}

pub fn staging(cfg: &Config) -> Result<TempDir> {
    Ok(tempfile::Builder::new()
        .prefix(&format!("{}-", std::process::id()))
        .tempdir_in(cfg.data.join(".staging"))?)
}
pub fn quarantine(cfg: &Config, path: &Path) -> Result<()> {
    let dest = cfg.data.join("quarantine");
    fs::create_dir_all(&dest)?;
    let holder = tempfile::tempdir_in(dest)?;
    fs::rename(path, holder.path().join(path.file_name().context("root")?))?;
    let _ = holder.keep();
    Ok(())
}
// Moving a directory between parents requires write permission on the
// directory itself (Linux updates ".."). Move the finished staging tree to
// a private sibling first, then seal its root before the publication rename.
pub fn publish_dir(cfg: &Config, tmp: TempDir, dest: &Path, readonly: bool) -> Result<()> {
    let sibling = dest.with_file_name(tmp.path().file_name().unwrap());
    fs::rename(tmp.path(), &sibling)?;
    chmod(&sibling, if readonly { 0o555 } else { 0o755 })?;
    if dest.try_exists()? {
        use std::{ffi::CString, os::unix::ffi::OsStrExt};
        let a = CString::new(sibling.as_os_str().as_bytes())?;
        let b = CString::new(dest.as_os_str().as_bytes())?;
        // SAFETY: these NUL-terminated paths live for the entire syscall.
        // Exchange keeps a running reader from seeing an absent view.
        let rc = unsafe {
            libc::renameat2(
                libc::AT_FDCWD,
                a.as_ptr(),
                libc::AT_FDCWD,
                b.as_ptr(),
                libc::RENAME_EXCHANGE,
            )
        };
        if rc != 0 {
            return Err(io::Error::last_os_error().into());
        }
        // Only the detached directory itself changes mode. Linked files stay untouched.
        if !sibling.is_symlink() {
            chmod(&sibling, 0o700)?;
        }
        quarantine(cfg, &sibling)?;
    } else {
        fs::rename(sibling, dest)?;
    }
    Ok(())
}
pub fn file_hash(p: &Path) -> Result<String> {
    let mut h = Sha256::new();
    io::copy(&mut File::open(p)?, &mut h)?;
    Ok(hex::encode(h.finalize()))
}
pub fn text(p: &Path) -> Result<&str> {
    p.to_str().context("non UTF-8 path")
}
pub fn entries(dir: &Path) -> Result<Vec<PathBuf>> {
    ensure!(
        !dir.is_symlink() && dir.is_dir(),
        "invalid tree {}",
        dir.display()
    );
    let mut paths = Vec::new();
    for e in WalkDir::new(dir).min_depth(1) {
        let e = e?;
        let p = e.path().strip_prefix(dir)?;
        if p != Path::new(COMPLETE) && p != Path::new(VIEW) {
            paths.push(p.to_owned());
        }
    }
    paths.sort_by(|a, b| a.as_os_str().cmp(b.as_os_str()));
    Ok(paths)
}
fn check_link(root: &Path, path: &Path) -> Result<PathBuf> {
    let target = fs::read_link(path)?;
    ensure!(
        target.is_relative() && path.canonicalize()?.starts_with(root.canonicalize()?),
        "link outside tree"
    );
    Ok(target)
}
pub fn tree_hash(root: &Path, readonly: bool) -> Result<String> {
    let mut h = Sha256::new();
    for rel in entries(root)? {
        let p = root.join(&rel);
        let m = p.symlink_metadata()?;
        let name = text(&rel)?;
        let (kind, mode, size, sum) = if m.is_file() {
            let mode = if readonly {
                0o444
            } else if m.permissions().mode() & 0o111 != 0 {
                0o755
            } else {
                0o644
            };
            ("F", mode, m.len().to_string(), file_hash(&p)?)
        } else if m.is_dir() {
            (
                "D",
                if readonly { 0o555 } else { 0o755 },
                "0".into(),
                String::new(),
            )
        } else if m.is_symlink() && !readonly {
            (
                "L",
                0o777,
                text(&check_link(root, &p)?)?.to_owned(),
                String::new(),
            )
        } else {
            bail!("unsupported entry {name}")
        };
        h.update(format!("{kind}\0{name}\0{mode:04o}\0{size}\0{sum}\n"));
    }
    Ok(hex::encode(h.finalize()))
}
pub fn chmod(p: &Path, mode: u32) -> Result<()> {
    Ok(fs::set_permissions(p, Permissions::from_mode(mode))?)
}
fn normalize(root: &Path, ro: bool) -> Result<()> {
    for rel in entries(root)?.into_iter().rev() {
        let p = root.join(rel);
        let m = p.symlink_metadata()?;
        if m.is_symlink() {
            continue;
        }
        let exec = m.is_dir() || (!ro && m.permissions().mode() & 0o111 != 0);
        chmod(
            &p,
            match (ro, exec) {
                (true, true) => 0o555,
                (true, false) => 0o444,
                (false, true) => 0o755,
                _ => 0o644,
            },
        )?;
    }
    Ok(())
}
pub fn tree(cfg: &Config, c: &Component) -> PathBuf {
    cfg.data.join("trees").join(&c.tree_sha256)
}
pub fn checked_tree(cfg: &Config, c: &Component) -> Result<bool> {
    let dir = tree(cfg, c);
    if !dir.try_exists()? {
        return Ok(false);
    }
    let marker: Value = read(&dir.join(COMPLETE))?;
    ensure!(
        marker["schema_version"] == 1
            && marker["tree_sha256"] == c.tree_sha256
            && marker["ownership"] == "managed"
            && marker["read_only_data"] == c.read_only_data,
        "invalid marker"
    );
    ensure!(
        tree_hash(&dir, c.read_only_data)? == c.tree_sha256,
        "SHA_MISMATCH {}",
        dir.display()
    );
    if c.read_only_data {
        for e in WalkDir::new(&dir) {
            let m = e?.metadata()?;
            ensure!(
                m.permissions().mode() & 0o7777 == if m.is_dir() { 0o555 } else { 0o444 },
                "mutable managed PDK"
            );
        }
    }
    Ok(true)
}

pub fn archive(cfg: &Config, c: &Component) -> PathBuf {
    let ext = if c.archive_name.ends_with(".bz2") {
        "tar.bz2"
    } else if c.archive_name.ends_with(".gz") || c.archive_name.ends_with(".tgz") {
        "tar.gz"
    } else {
        "tar"
    };
    cfg.data
        .join("objects/sha256")
        .join(&c.archive_sha256)
        .join(format!("archive.{ext}"))
}
pub fn valid_archive(path: &Path, c: &Component) -> Result<bool> {
    Ok(path.is_file() && path.metadata()?.len() == c.size && file_hash(path)? == c.archive_sha256)
}

// No unpacking through symlinks. Resolve links only after all regular entries
// have been created. Reject devices and paths outside the prefix. Expand tar hard links as copies.
fn unpack(archive: &Path, root: &Path, prefix: &str) -> Result<()> {
    let file = File::open(archive)?;
    let stream: Box<dyn Read> = match archive.extension().and_then(|e| e.to_str()) {
        Some("gz" | "tgz") => Box::new(flate2::read::GzDecoder::new(file)),
        Some("bz2") => Box::new(bzip2::read::BzDecoder::new(file)),
        _ => Box::new(file),
    };
    let mut links = vec![];
    let mut copies = vec![];
    for entry in tar::Archive::new(stream).entries()? {
        let mut entry = entry?;
        let path = entry.path()?.into_owned();
        contract::relative(&path)?;
        if path == Path::new(".") && entry.header().entry_type().is_dir() {
            continue;
        }
        let path = path.strip_prefix(".").unwrap_or(&path);
        ensure!(
            !path.file_name().is_some_and(|n| n == COMPLETE || n == VIEW),
            "reserved marker"
        );
        let rel = path
            .strip_prefix(prefix)
            .context("unexpected archive prefix")?;
        let dest = root.join(rel);
        let ty = entry.header().entry_type();
        if ty.is_dir() {
            fs::create_dir_all(dest)?;
            continue;
        }
        fs::create_dir_all(dest.parent().context("entry parent")?)?;
        if ty.is_file() {
            let mode = entry.header().mode()?;
            let mut out = File::create_new(&dest)?;
            io::copy(&mut entry, &mut out)?;
            chmod(&dest, mode & 0o777)?;
        } else if ty.is_hard_link() {
            let source = entry.link_name()?.context("hardlink target")?;
            contract::relative(&source)?;
            let name = source
                .strip_prefix(".")
                .unwrap_or(&source)
                .strip_prefix(prefix)?;
            copies.push((root.join(name), dest));
        } else if ty.is_symlink() {
            links.push((
                entry.link_name()?.context("link target")?.into_owned(),
                dest,
            ));
        } else {
            bail!("unsupported tar entry {}", path.display());
        }
    }
    for (source, dest) in copies {
        ensure!(
            source.is_file() && !dest.try_exists()?,
            "invalid tar hardlink"
        );
        fs::copy(source, dest)?;
    }
    for (target, dest) in links {
        symlink(target, dest)?;
    }
    Ok(())
}
fn copy_seed(root: &Path, seed: &Path) -> Result<()> {
    for rel in entries(seed)? {
        let src = seed.join(&rel);
        let dst = root.join(rel);
        let m = src.symlink_metadata()?;
        if m.is_dir() {
            fs::create_dir(&dst)?;
        } else if m.is_file() {
            fs::copy(src, dst)?;
        } else if m.is_symlink() {
            symlink(check_link(seed, &src)?, dst)?;
        } else {
            bail!("unsupported seed entry");
        }
    }
    Ok(())
}
pub fn publish_tree(
    cfg: &Config,
    id: &str,
    c: &Component,
    seed: Option<&Path>,
    url: &str,
) -> Result<()> {
    let _lock = cfg.lock(&format!("tree-{}", c.tree_sha256))?;
    let dest = tree(cfg, c);
    if checked_tree(cfg, c).unwrap_or(false) {
        return Ok(());
    }
    cfg.stage(id, "extract");
    let tmp = staging(cfg)?;
    let root = tmp.path();
    match seed {
        Some(p) if p.is_dir() => copy_seed(root, p)?,
        p => {
            let archive = p.map(Path::to_owned).unwrap_or_else(|| archive(cfg, c));
            ensure!(valid_archive(&archive, c)?, "SHA_MISMATCH {id}");
            unpack(&archive, root, &c.strip_prefix)?;
        }
    }
    ensure!(
        !root.join(COMPLETE).try_exists()? && !root.join(VIEW).try_exists()?,
        "reserved marker in archive"
    );
    ensure!(
        tree_hash(root, c.read_only_data)? == c.tree_sha256,
        "SHA_MISMATCH tree {id}"
    );
    normalize(root, c.read_only_data)?;
    write(
        &root.join(COMPLETE),
        &json!({"schema_version":1,"component_id":id,"tree_sha256":c.tree_sha256,"archive_sha256":c.archive_sha256,"ownership":"managed","read_only_data":c.read_only_data,"verified_at":chrono::Utc::now(),"source_url":url}),
    )?;
    chmod(&root.join(COMPLETE), 0o444)?;
    publish_dir(cfg, tmp, &dest, c.read_only_data)
}

pub fn view_digest(spec: &Value) -> Result<String> {
    Ok(crypto::hash(crypto::canonical(spec)?))
}
