use crate::{config::Config, contract, store};
use anyhow::{ensure, Context, Result};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::{self, File},
    os::fd::AsRawFd,
    path::{Path, PathBuf},
};

#[derive(Serialize, Deserialize, Clone, Debug)]
pub struct Layer {
    pub id: String,
    pub tree_sha256: String,
    pub dest: String,
}
#[derive(Serialize, Deserialize, Clone, Debug)]
pub struct View {
    pub schema_version: u32,
    pub kind: String,
    pub pdk_profile: String,
    pub layers: Vec<Layer>,
}
impl View {
    pub fn digest(&self) -> Result<String> {
        store::view_digest(&serde_json::to_value(self)?)
    }
    pub fn path(&self, cfg: &Config) -> Result<PathBuf> {
        Ok(cfg.data.join("views/pdk").join(self.digest()?))
    }
    pub fn valid(&self, cfg: &Config) -> Result<bool> {
        let path = self.path(cfg)?;
        if !path.is_dir() {
            return Ok(false);
        }
        let m: Value = store::read(&path.join(store::VIEW))?;
        let spec: View = serde_json::from_value(m.clone())?;
        Ok(m["view_sha256"] == self.digest()?
            && spec.digest()? == self.digest()?
            && m["content_sha256"] == store::tree_hash(&path, true)?
            && (cfg.opt.materialize != "copy" || m["materialize_mode"] == "copy"))
    }
}
fn clone_file(src: &Path, dst: &Path, copy: bool, allow_link: bool) -> Result<&'static str> {
    if !copy {
        let source = File::open(src)?;
        let dest = File::create_new(dst)?;
        // SAFETY: both descriptors are live, the FICLONE argument is an fd.
        if unsafe { libc::ioctl(dest.as_raw_fd(), libc::FICLONE, source.as_raw_fd()) } == 0 {
            store::chmod(dst, 0o444)?;
            return Ok("reflink");
        }
        drop(dest);
        fs::remove_file(dst)?;
        if allow_link && fs::hard_link(src, dst).is_ok() {
            return Ok("hardlink");
        }
    }
    fs::copy(src, dst)?;
    store::chmod(dst, 0o444)?;
    Ok("copy")
}

type Checksums = BTreeMap<PathBuf, String>;

fn read_checksums(manifest: &Path, sums: &mut Checksums) -> Result<()> {
    parse_checksums(manifest, &fs::read_to_string(manifest)?, sums)
}

fn parse_checksums(manifest: &Path, contents: &str, sums: &mut Checksums) -> Result<()> {
    for line in contents
        .lines()
        .filter(|s| !s.is_empty() && !s.starts_with('#'))
    {
        let (hash, name) = line
            .split_once(char::is_whitespace)
            .with_context(|| format!("invalid checksum in {}", manifest.display()))?;
        contract::digest(hash)?;
        let name = name
            .trim_start()
            .trim_start_matches('*')
            .trim_start_matches("./");
        contract::relative(Path::new(name))?;
        ensure!(!name.is_empty(), "empty PDK checksum path");
        ensure!(
            sums.insert(name.into(), hash.into()).is_none(),
            "duplicate PDK file: {name}"
        );
    }
    Ok(())
}

fn load_manifests(root: &Path) -> Result<Option<Checksums>> {
    let base = root.join("sha256/release-files.sha256");
    let ccs = root.join("sha256/release-ccs-lib-files.sha256");
    let legacy = root.join("release-files.sha256");
    let mut sums = BTreeMap::new();
    let has_ccs = ccs.try_exists()?;
    if base.try_exists()? || has_ccs {
        ensure!(!legacy.try_exists()?, "ambiguous PDK manifests");
        ensure!(base.is_file(), "missing sha256/release-files.sha256");
        read_checksums(&base, &mut sums)?;
        if has_ccs {
            read_checksums(&ccs, &mut sums)?;
        }
    } else if legacy.try_exists()? {
        read_checksums(&legacy, &mut sums)?;
    } else {
        return Ok(None);
    }
    Ok(Some(sums))
}

fn verify_checksum(sums: &Checksums, src: &Path, rel: &Path) -> Result<()> {
    let expected = sums.get(rel).with_context(|| {
        format!(
            "SHA_MISMATCH missing checksum for upstream PDK file {}",
            rel.display()
        )
    })?;
    ensure!(
        *expected == store::file_hash(src)?,
        "SHA_MISMATCH upstream PDK file {}",
        rel.display()
    );
    Ok(())
}

fn digital_payload(rel: &Path) -> bool {
    matches!(
        rel.extension().and_then(|s| s.to_str()),
        Some("lib" | "gds")
    )
}

fn verify_managed_file(sums: &Checksums, src: &Path, rel: &Path, supplement: bool) -> Result<()> {
    if digital_payload(rel) {
        // The v2 base already contains IO Liberty and device model files.
        // Managed views verify those files via the signed base tree digest.
        if !supplement
            && !sums.contains_key(rel)
            && rel.extension().is_some_and(|ext| ext == "lib")
            && (rel.starts_with("IP/IO/liberty")
                || rel.starts_with("model/hspice")
                || rel.starts_with("model/spectre"))
        {
            return Ok(());
        }
        verify_checksum(sums, src, rel)?;
    }
    Ok(())
}

fn verify_pdk_version(root: &Path) -> Result<()> {
    let path = root.join("VERSION");
    let version = fs::read_to_string(&path)
        .with_context(|| format!("cannot read {} (expected ics55-v2 PDK)", path.display()))?;
    ensure!(
        version.trim() == "ics55-v2",
        "expected ics55-v2 PDK in {}",
        path.display()
    );
    Ok(())
}

fn analog_path(rel: &Path) -> bool {
    rel.starts_with("virtuoso") || rel.starts_with("pv/XRC") || rel.starts_with("techfile/nxtgrd")
}

// Inspect the entire external layout before opening VERSION, manifests or payloads.
// The three links created by release-views.sh are outside the checksum lists.
fn external_files(root: &Path) -> Result<BTreeSet<PathBuf>> {
    ensure!(root.symlink_metadata()?.is_dir(), "invalid PDK root");
    let mut files = BTreeSet::new();
    let mut targets = Vec::new();
    for entry in walkdir::WalkDir::new(root)
        .follow_root_links(false)
        .min_depth(1)
    {
        let entry = entry?;
        let rel = entry.path().strip_prefix(root)?;
        let kind = entry.file_type();
        if matches!(
            rel.to_str(),
            Some("virtuoso/display.drf" | "virtuoso/icsprout55.layermap" | "virtuoso/techfile.tf")
        ) {
            let target = Path::new("techfile").join(entry.file_name());
            let expected = Path::new("..").join(&target);
            ensure!(
                kind.is_symlink()
                    && fs::read_link(entry.path())?.as_os_str() == expected.as_os_str(),
                "invalid external PDK link {}",
                rel.display()
            );
            targets.push(target);
        } else if kind.is_file() {
            files.insert(rel.to_owned());
        } else {
            ensure!(
                kind.is_dir(),
                "unsupported external PDK entry {}",
                rel.display()
            );
        }
    }
    for target in targets {
        ensure!(
            files.contains(&target),
            "missing PDK link target {}",
            target.display()
        );
    }
    Ok(files)
}

pub fn verify_external(root: &Path) -> Result<()> {
    let files = external_files(root)?;
    verify_pdk_version(root)?;
    let digital = load_manifests(root)?.context("missing PDK release-files.sha256")?;
    // External roots lack a signed base tree. Only accept known base libraries
    // when the release manifests omit them, never an entire IO or model directory.
    let mut base = Checksums::new();
    parse_checksums(
        Path::new("ics55-v2-base-libs.sha256"),
        include_str!("../ics55-v2-base-libs.sha256"),
        &mut base,
    )?;
    let mut analog = Checksums::new();
    let manifest = root.join("sha256/release-analog-files.sha256");
    if manifest.try_exists()? {
        read_checksums(&manifest, &mut analog)?;
    }
    // A digital-only checkout can ship the analog manifest without extracting it.
    // Once analog files are installed, check for deletions as well as modifications.
    let has_analog = files.iter().any(|rel| analog_path(rel));
    for rel in analog.keys() {
        ensure!(
            !digital.contains_key(rel),
            "duplicate PDK file: {}",
            rel.display()
        );
        ensure!(
            analog_path(rel),
            "invalid analog PDK path {}",
            rel.display()
        );
        ensure!(
            !has_analog || files.contains(rel),
            "SHA_MISMATCH missing upstream PDK file {}",
            rel.display()
        );
    }
    for rel in digital.keys() {
        ensure!(
            !analog_path(rel),
            "invalid digital PDK path {}",
            rel.display()
        );
    }
    for rel in files {
        let src = root.join(&rel);
        if analog_path(&rel) {
            verify_checksum(&analog, &src, &rel)?;
        } else if digital.contains_key(&rel) {
            verify_checksum(&digital, &src, &rel)?;
        } else if digital_payload(&rel) && !rel.starts_with("IP/PLL/ics55_ecos_pll") {
            // The optional PLL submodule is separate from the digital release.
            verify_checksum(&base, &src, &rel)?;
        }
    }
    Ok(())
}

// The caller has checked every constituent tree against its signed digest.
pub fn build(cfg: &Config, spec: &View, force: bool) -> Result<PathBuf> {
    let digest = spec.digest()?;
    let _guard = cfg.lock(&format!("view-{digest}"))?;
    let dst = spec.path(cfg)?;
    if !force && spec.valid(cfg).unwrap_or(false) {
        return Ok(dst);
    }
    cfg.stage(&spec.pdk_profile, "materialize");
    let tmp = store::staging(cfg)?;
    let root = tmp.path();
    let mut modes = BTreeSet::new();
    let mut sums = None;
    for layer in &spec.layers {
        contract::digest(&layer.tree_sha256)?;
        contract::relative(Path::new(&layer.dest))?;
        let src = cfg.data.join("trees").join(&layer.tree_sha256);
        let marker: Value = store::read(&src.join(store::COMPLETE))?;
        ensure!(
            marker["ownership"] == "managed"
                && marker["read_only_data"] == true
                && marker["tree_sha256"] == layer.tree_sha256,
            "invalid PDK layer"
        );
        let layer_sums = load_manifests(&src)?;
        let supplement = layer_sums.is_none();
        if let Some(base) = layer_sums {
            ensure!(sums.is_none(), "multiple PDK manifests");
            sums = Some(base);
        }
        let manifest = sums
            .as_ref()
            .context("base must provide release-files.sha256 first")?;
        for file in store::entries(&src)? {
            let rel = Path::new(&layer.dest).join(&file);
            let from = src.join(&file);
            let to = root.join(&rel);
            let meta = from.symlink_metadata()?;
            if meta.is_dir() {
                fs::create_dir_all(to)?;
                continue;
            }
            ensure!(
                meta.is_file() && !to.try_exists()?,
                "PDK file collision: {}",
                rel.display()
            );
            verify_managed_file(manifest, &from, &rel, supplement)?;
            fs::create_dir_all(to.parent().unwrap())?;
            modes.insert(clone_file(
                &from,
                &to,
                cfg.opt.materialize == "copy",
                supplement,
            )?);
        }
    }
    verify_pdk_version(root)?;
    let mut marker = serde_json::to_value(spec)?;
    marker["view_sha256"] = json!(digest);
    marker["materialize_mode"] = json!(if modes.len() == 1 {
        modes.first().unwrap()
    } else {
        "mixed"
    });
    marker["materialize_modes"] = json!(modes);
    marker["content_sha256"] = json!(store::tree_hash(root, true)?);
    store::write(&root.join(store::VIEW), &marker)?;
    store::chmod(&root.join(store::VIEW), 0o444)?;
    // Only these newly-created directories belong to the view. Never chmod linked files.
    for entry in walkdir::WalkDir::new(root)
        .min_depth(1)
        .contents_first(true)
    {
        let e = entry?;
        if e.file_type().is_dir() {
            store::chmod(e.path(), 0o555)?;
        }
    }
    store::publish_dir(cfg, tmp, &dst, true)?;
    Ok(dst)
}
