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
        replace_dir(cfg, &sibling, dest, exchange(&sibling, dest))?;
    } else {
        fs::rename(sibling, dest)?;
    }
    Ok(())
}

fn exchange(sibling: &Path, dest: &Path) -> io::Result<()> {
    use std::{ffi::CString, os::unix::ffi::OsStrExt};
    let a = CString::new(sibling.as_os_str().as_bytes())?;
    let b = CString::new(dest.as_os_str().as_bytes())?;
    // Use the syscall directly because musl lacks a renameat2 wrapper.
    // SAFETY: the arguments follow the Linux renameat2 ABI and both
    // NUL-terminated paths remain valid for the duration of the call.
    let rc = unsafe {
        libc::syscall(
            libc::SYS_renameat2,
            libc::AT_FDCWD as libc::c_long,
            a.as_ptr(),
            libc::AT_FDCWD as libc::c_long,
            b.as_ptr(),
            libc::RENAME_EXCHANGE as libc::c_ulong,
        )
    };
    if rc == 0 {
        Ok(())
    } else {
        Err(io::Error::last_os_error())
    }
}

fn replace_dir(cfg: &Config, sibling: &Path, dest: &Path, exchanged: io::Result<()>) -> Result<()> {
    let old = match exchanged {
        Ok(()) => sibling,
        Err(e)
            if matches!(
                e.raw_os_error(),
                Some(libc::ENOSYS | libc::EINVAL | libc::EOPNOTSUPP)
            ) =>
        {
            dest
        }
        Err(e) => return Err(e.into()),
    };
    // Only change the old directory, never a symlink target.
    if !old.is_symlink() {
        chmod(old, 0o700)?;
    }
    quarantine(cfg, old)?;
    if old == dest {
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
// Resolve existing links component by component, keeping missing suffixes
// lexical. A link followed by ".." can escape even if the raw path looks safe.
fn resolve_link(root: &Path, dir: &mut PathBuf, target: &Path, hops: &mut usize) -> Result<()> {
    use std::path::Component as Part;
    for part in target.components() {
        match part {
            Part::CurDir => (),
            Part::ParentDir => ensure!(dir.pop(), "link outside tree"),
            Part::Normal(name) => {
                dir.push(name);
                let path = root.join(&*dir);
                match path.symlink_metadata() {
                    Ok(m) if m.is_symlink() => {
                        ensure!(*hops < 40, "too many symbolic links");
                        *hops += 1;
                        dir.pop();
                        resolve_link(root, dir, &fs::read_link(path)?, hops)?;
                    }
                    Ok(_) => (),
                    Err(e) if e.kind() == io::ErrorKind::NotFound => (),
                    Err(e) => return Err(e.into()),
                }
            }
            _ => bail!("link outside tree"),
        }
    }
    Ok(())
}

fn check_link(root: &Path, path: &Path) -> Result<PathBuf> {
    let target = fs::read_link(path)?;
    let mut dir = path
        .strip_prefix(root)?
        .parent()
        .context("link parent")?
        .to_owned();
    // Match the publisher's lexical containment check independently of expansion.
    let mut depth = dir.components().count();
    for part in target.components() {
        match part {
            std::path::Component::Normal(_) => depth += 1,
            std::path::Component::ParentDir => {
                depth = depth.checked_sub(1).context("link outside tree")?
            }
            _ => (),
        }
    }
    resolve_link(root, &mut dir, &target, &mut 1)?;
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
    } else if c.archive_name.ends_with(".xz") || c.archive_name.ends_with(".txz") {
        "tar.xz"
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
        Some("xz" | "txz") => Box::new(lzma_rust2::XzReader::new(io::BufReader::new(file), true)),
        Some("bz2") => Box::new(bzip2::read::BzDecoder::new(file)),
        _ => Box::new(file),
    };
    let mut links = vec![];
    let mut copies = vec![];
    for entry in tar::Archive::new(stream).entries()? {
        let mut entry = entry?;
        // GitHub records the commit in a global PAX header outside the
        // archive's top directory. It is metadata, never a file to unpack.
        if entry.header().entry_type().is_pax_global_extensions() {
            continue;
        }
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

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cli::Cli;
    use clap::Parser;
    use std::io::Write;

    fn config(home: &Path) -> Config {
        Config::new(
            Cli::parse_from(["ecosup", "--ecos-home", home.to_str().unwrap(), "install"]).global,
        )
        .unwrap()
    }

    #[test]
    fn git_archive_metadata_precedes_the_pdk_prefix() -> Result<()> {
        for kind in [tar::EntryType::XGlobalHeader, tar::EntryType::Regular] {
            let temp = tempfile::tempdir()?;
            let archive = temp.path().join("pdk.tar");
            let out = temp.path().join("out");
            let mut tar = tar::Builder::new(File::create(&archive)?);
            for (ty, name, body) in [
                (kind, "pax_global_header", "15 comment=abc\n"),
                (tar::EntryType::Regular, "pdk/VERSION", "ics55-v2\n"),
            ] {
                let mut header = tar::Header::new_ustar();
                header.set_entry_type(ty);
                header.set_size(body.len() as u64);
                header.set_mode(0o644);
                tar.append_data(&mut header, name, body.as_bytes())?;
            }
            tar.finish()?;
            let result = unpack(&archive, &out, "pdk");
            if kind.is_pax_global_extensions() {
                result?;
                assert_eq!(fs::read_to_string(out.join("VERSION"))?, "ics55-v2\n");
                assert!(!out.join("pax_global_header").exists());
            } else {
                assert!(result
                    .unwrap_err()
                    .to_string()
                    .contains("unexpected archive prefix"));
            }
        }
        Ok(())
    }

    #[test]
    fn riscv_multistream_xz_archive() -> Result<()> {
        use lzma_rust2::{XzOptions, XzWriter};
        let home = tempfile::tempdir()?;
        let cfg = config(home.path());
        let mut tar = tar::Builder::new(Vec::new());
        let mut header = tar::Header::new_gnu();
        let body = b"compiler";
        header.set_size(body.len() as u64);
        header.set_mode(0o755);
        header.set_cksum();
        tar.append_data(&mut header, "riscv/bin/riscv-gcc", &body[..])?;
        let tar = tar.into_inner()?;
        let mut bytes = vec![];
        // Force the decoder to cross a stream boundary to read the payload.
        for part in [&tar[..512], &tar[512..]] {
            let mut writer = XzWriter::new(&mut bytes, XzOptions::with_preset(0))?;
            writer.write_all(part)?;
            writer.finish()?;
        }
        let expected = crypto::hash(format!(
            "D\0bin\x000755\x000\0\nF\0bin/riscv-gcc\x000755\x008\0{}\n",
            crypto::hash(body)
        ));
        for name in ["riscv.tar.xz", "riscv.txz"] {
            let c: Component = serde_json::from_value(json!({
                "archive_name": name, "archive_sha256": crypto::hash(&bytes),
                "tree_sha256": expected, "size": bytes.len(), "read_only_data": false, "strip_prefix":"riscv"
            }))?;
            c.validate()?;
            let path = archive(&cfg, &c);
            assert!(path.ends_with("archive.tar.xz"));
            fs::create_dir_all(path.parent().unwrap())?;
            fs::write(&path, vec![0; bytes.len()])?;
            assert!(!valid_archive(&path, &c)?);
            fs::write(&path, &bytes)?;
            assert!(valid_archive(&path, &c)?);
            let seed = home.path().join(name);
            fs::copy(path, &seed)?;
            let out = tempfile::tempdir()?;
            unpack(&seed, out.path(), &c.strip_prefix)?;
            assert_eq!(fs::read(out.path().join("bin/riscv-gcc"))?, body);
            assert_eq!(tree_hash(out.path(), false)?, expected);
        }
        Ok(())
    }

    #[test]
    fn dangling_links_must_stay_inside_tree_even_after_expansion() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let root = dir.path();
        fs::create_dir(root.join("bin"))?;
        symlink("../missing/file", root.join("bin/gcc"))?;
        tree_hash(root, false)?;
        symlink(".", root.join("alias"))?;
        for target in ["/missing", "../missing", "alias/../missing", "loop"] {
            let path = root.join("loop");
            symlink(target, &path)?;
            assert!(tree_hash(root, false).is_err(), "{target}");
            fs::remove_file(path)?;
        }
        Ok(())
    }

    #[test]
    fn exchange_swaps_directory_contents() -> Result<()> {
        let temp = tempfile::tempdir()?;
        let sibling = temp.path().join("sibling");
        let dest = temp.path().join("dest");
        fs::create_dir(&sibling)?;
        fs::create_dir(&dest)?;
        fs::write(sibling.join("version"), b"new")?;
        fs::write(dest.join("version"), b"old")?;

        if let Err(e) = exchange(&sibling, &dest) {
            if matches!(
                e.raw_os_error(),
                Some(libc::ENOSYS | libc::EINVAL | libc::EOPNOTSUPP)
            ) {
                return Ok(());
            }
            return Err(e.into());
        }
        assert_eq!(fs::read(sibling.join("version"))?, b"old");
        assert_eq!(fs::read(dest.join("version"))?, b"new");
        Ok(())
    }

    #[test]
    fn unsupported_exchange_quarantines_only_the_old_directory() -> Result<()> {
        for code in [libc::ENOSYS, libc::EINVAL, libc::EOPNOTSUPP, libc::EACCES] {
            let home = tempfile::tempdir()?;
            let cfg = config(home.path());
            let old = cfg.data.join("trees/old");
            let new = cfg.data.join("trees/new");
            fs::create_dir(&old)?;
            fs::create_dir(&new)?;
            fs::write(old.join("old"), b"old")?;
            fs::write(new.join("new"), b"new")?;
            chmod(&old, 0o555)?;
            let result = replace_dir(&cfg, &new, &old, Err(io::Error::from_raw_os_error(code)));
            if code == libc::EACCES {
                assert!(result.is_err());
                assert!(old.join("old").exists() && new.is_dir());
                chmod(&old, 0o700)?;
            } else {
                result?;
                assert!(old.join("new").exists() && !new.exists());
                let holder = cfg.data.join("quarantine").read_dir()?.next().unwrap()?;
                assert!(holder.path().join("old/old").exists());
            }
        }
        Ok(())
    }
}
