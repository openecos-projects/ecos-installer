use crate::{
    config::{persistent, Config},
    contract, store,
};
use anyhow::{ensure, Context, Result};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    collections::{BTreeMap, BTreeSet},
    ffi::OsStr,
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

struct DigitalManifests {
    base: Checksums,
    all: Checksums,
}

fn load_manifests(root: &Path) -> Result<Option<DigitalManifests>> {
    let base_path = root.join("sha256/release-files.sha256");
    let ccs_path = root.join("sha256/release-ccs-lib-files.sha256");
    let legacy_path = root.join("release-files.sha256");
    let mut base = BTreeMap::new();
    let mut all = BTreeMap::new();
    let has_ccs = ccs_path.try_exists()?;
    if base_path.try_exists()? || has_ccs {
        ensure!(
            !legacy_path.try_exists()?,
            "ambiguous PDK manifests in {} (found both sha256/release-files.sha256 and root release-files.sha256)",
            root.display()
        );
        ensure!(
            base_path.is_file(),
            "missing sha256/release-files.sha256 in {} (required alongside sha256/release-ccs-lib-files.sha256)",
            root.display()
        );
        read_checksums(&base_path, &mut base)?;
        all.extend(base.iter().map(|(k, v)| (k.clone(), v.clone())));
        if has_ccs {
            read_checksums(&ccs_path, &mut all)?;
        }
    } else if legacy_path.try_exists()? {
        read_checksums(&legacy_path, &mut base)?;
        all.extend(base.iter().map(|(k, v)| (k.clone(), v.clone())));
    } else {
        return Ok(None);
    }
    Ok(Some(DigitalManifests { base, all }))
}

fn verify_checksum(sums: &Checksums, src: &Path, rel: &Path) -> Result<()> {
    let expected = sums.get(rel).with_context(|| {
        format!(
            "SHA_MISMATCH missing checksum for upstream PDK file {} (unexpected or unlisted PDK payload)",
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
    let version = fs::read_to_string(&path).with_context(|| {
        format!(
            "cannot read {} (missing VERSION file; expected ics55-v2 PDK)",
            path.display()
        )
    })?;
    let actual = version.trim();
    if actual != "ics55-v2" {
        // Avoid interpolating arbitrary untrusted content (which could contain uppercase
        // error taxonomy tokens) into classified error strings.
        let safe_label = !actual.is_empty()
            && actual.len() <= 32
            && actual.bytes().all(|b| {
                b.is_ascii_lowercase() || b.is_ascii_digit() || matches!(b, b'-' | b'_' | b'.')
            });
        if safe_label {
            anyhow::bail!(
                "expected ics55-v2 PDK in {}, found {actual:?}",
                path.display()
            );
        } else {
            anyhow::bail!(
                "expected ics55-v2 PDK in {} (unsupported VERSION content)",
                path.display()
            );
        }
    }
    Ok(())
}

fn analog_path(rel: &Path) -> bool {
    rel.starts_with("virtuoso") || rel.starts_with("pv/XRC") || rel.starts_with("techfile/nxtgrd")
}

fn is_top_level_git(entry: &walkdir::DirEntry) -> bool {
    entry.depth() == 1
        && entry.file_name() == OsStr::new(".git")
        && (entry.file_type().is_dir() || entry.file_type().is_file())
}

// Inspect the entire external layout before opening VERSION, manifests or payloads.
// Skip only a top-level .git directory or worktree pointer file; never relax checks on PDK files.
// The three links created by release-views.sh are outside the checksum lists.
fn external_files(root: &Path) -> Result<BTreeSet<PathBuf>> {
    ensure!(
        root.symlink_metadata()
            .with_context(|| format!("cannot inspect external PDK root {}", root.display()))?
            .is_dir(),
        "invalid external PDK root {}: not a directory",
        root.display()
    );
    let mut files = BTreeSet::new();
    let mut targets = Vec::new();
    for entry in walkdir::WalkDir::new(root)
        .follow_root_links(false)
        .min_depth(1)
        .into_iter()
        .filter_entry(|e| !is_top_level_git(e))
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
                "invalid external PDK link {} (expected relative symlink to {})",
                rel.display(),
                expected.display()
            );
            targets.push(target);
        } else if kind.is_file() {
            files.insert(rel.to_owned());
        } else {
            ensure!(
                kind.is_dir(),
                "unsupported external PDK entry {} ({}; only regular files, directories, and the three virtuoso/ technology symlinks are allowed)",
                rel.display(),
                if kind.is_symlink() {
                    "unexpected symlink"
                } else {
                    "special file"
                }
            );
        }
    }
    for target in targets {
        ensure!(
            files.contains(&target),
            "missing external PDK link target {}",
            target.display()
        );
    }
    Ok(files)
}

fn canonical_ics55_required_files(pdk_profile: &str) -> Vec<PathBuf> {
    const VTS: [&str; 3] = ["HVT", "LVT", "SVT"];
    const CORE: [&str; 3] = ["ss_v1p08_125c", "tt_v1p2_25c", "ff_v1p32_-40c"];
    const STA: [&str; 2] = ["ss_v1p08_-40c", "ff_v1p32_125c"];
    const EXTRA: [&str; 11] = [
        "ss_v0p9_-40c",
        "ss_v0p9_85c",
        "ss_v0p9_125c",
        "ss_v1p08_85c",
        "ff_v1p1_-40c",
        "ff_v1p1_85c",
        "ff_v1p1_125c",
        "ff_v1p32_85c",
        "tt_v1p0_25c",
        "tt_v1p0_85c",
        "tt_v1p2_85c",
    ];
    let mut required = vec![
        PathBuf::from("IP/IO/gds/IC055L_GPIO3P3V_CDG_6M_0901.gds"),
        PathBuf::from("IP/IO/gds/IC055L_PAD_1P6M_5IM_T4M2.gds"),
    ];
    let mut corners: Vec<&str> = CORE.to_vec();
    if pdk_profile != "ics55-9t-lite" {
        corners.extend_from_slice(&STA);
    }
    if pdk_profile == "ics55-9t-full" {
        corners.extend_from_slice(&EXTRA);
    }
    for vt in VTS {
        let group = format!("IP/STD_cell/ICsprout55_SC9T_BASIC_{vt}");
        required.push(PathBuf::from(format!(
            "{group}/gds/ICsprout55_9T{vt}_basic.gds"
        )));
        for corner in &corners {
            required.push(PathBuf::from(format!(
                "{group}/liberty/ICsprout55_9T{vt}_{corner}_basic_nldm.lib"
            )));
        }
    }
    required
}

fn is_canonical_ics55_manifest(base_digital: &Checksums) -> bool {
    base_digital.keys().any(|rel| {
        let s = rel.to_string_lossy();
        s.starts_with("IP/STD_cell/ICsprout55_SC9T_BASIC_") || s.starts_with("IP/IO/gds/IC055L_")
    })
}

fn check_external_completeness(
    root: &Path,
    files: &BTreeSet<PathBuf>,
    base_digital: &Checksums,
    all_digital: &Checksums,
    pdk_profile: &str,
) -> Result<()> {
    let missing: Vec<PathBuf> = if is_canonical_ics55_manifest(base_digital) {
        canonical_ics55_required_files(pdk_profile)
            .into_iter()
            .filter(|rel| !base_digital.contains_key(rel) || !files.contains(rel))
            .collect()
    } else {
        ensure!(
            !base_digital.is_empty(),
            "incomplete external PDK at {}: release-files.sha256 lists no digital payload files",
            root.display()
        );
        base_digital
            .keys()
            .filter(|rel| !rel.to_string_lossy().ends_with("_ccs.lib"))
            .filter(|rel| !files.contains(*rel))
            .cloned()
            .collect()
    };
    if let Some(first) = missing.first() {
        let extra = missing.len().saturating_sub(1);
        let suffix = if extra > 0 {
            format!(" (and {extra} more)")
        } else {
            String::new()
        };
        anyhow::bail!(
            "incomplete external PDK at {} for {pdk_profile}: missing required digital release file {}{suffix}; extract the ICS55 release archives or pass --managed-pdk",
            root.display(),
            first.display()
        );
    }
    // Check partial CCS groups: if any file in a (Vt, process) CCS archive is present,
    // require the entire group declared in the CCS manifest to be present.
    let mut ccs_groups: BTreeMap<(String, String), Vec<&Path>> = BTreeMap::new();
    for rel in all_digital.keys() {
        let s = rel.to_string_lossy();
        if let Some(rest) = s.strip_prefix("IP/STD_cell/ICsprout55_SC9T_BASIC_") {
            if let Some((vt, tail)) = rest.split_once("/liberty/ICsprout55_9T") {
                if tail.ends_with("_basic_ccs.lib") {
                    if let Some(proc_prefix) = tail
                        .strip_prefix(vt)
                        .and_then(|t| t.strip_prefix('_'))
                        .and_then(|t| t.get(..2))
                    {
                        ccs_groups
                            .entry((vt.to_owned(), proc_prefix.to_owned()))
                            .or_default()
                            .push(rel.as_path());
                    }
                }
            }
        }
    }
    for ((vt, proc_prefix), group) in ccs_groups {
        let present = group.iter().filter(|p| files.contains(**p)).count();
        if present > 0 && present < group.len() {
            let first = group.iter().find(|p| !files.contains(**p)).unwrap();
            anyhow::bail!(
                "incomplete external PDK CCS group ({vt}/{proc_prefix}) at {}: missing {}; extract the complete CCS archive or remove partial CCS files",
                root.display(),
                first.display()
            );
        }
    }
    Ok(())
}

pub fn validate_external_root(
    cfg: &Config,
    path: &Path,
    required_profile: Option<&str>,
) -> Result<PathBuf> {
    let root = path
        .canonicalize()
        .with_context(|| format!("cannot access external PDK directory {}", path.display()))?;
    store::text(&root)?;
    persistent(&root)?;
    ensure!(
        !root.starts_with(&cfg.data)
            && !root.join(store::VIEW).try_exists()?
            && !root.join(store::COMPLETE).try_exists()?,
        "managed ecosup storage path {} cannot be bound as an external PDK; use --managed-pdk instead",
        root.display()
    );
    let (files, manifests) = verify_external_inner(&root)?;
    if let Some(profile) = required_profile {
        check_external_completeness(&root, &files, &manifests.base, &manifests.all, profile)?;
    }
    Ok(root)
}

pub fn verify_external(root: &Path) -> Result<()> {
    verify_external_inner(root).map(|_| ())
}

fn verify_external_inner(root: &Path) -> Result<(BTreeSet<PathBuf>, DigitalManifests)> {
    let files = external_files(root)?;
    verify_pdk_version(root)?;
    let manifests = load_manifests(root)?.with_context(|| {
        format!(
            "missing PDK release-files.sha256 in {} (expected sha256/release-files.sha256 or release-files.sha256)",
            root.display()
        )
    })?;
    let digital = &manifests.all;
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
    for rel in digital.keys().chain(analog.keys()) {
        ensure!(
            !rel.starts_with(".git"),
            "invalid PDK manifest path {} under .git",
            rel.display()
        );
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
    for rel in &files {
        let src = root.join(rel);
        if analog_path(rel) {
            verify_checksum(&analog, &src, rel)?;
        } else if digital.contains_key(rel) {
            verify_checksum(digital, &src, rel)?;
        } else if digital_payload(rel) && !rel.starts_with("IP/PLL/ics55_ecos_pll") {
            // The optional PLL submodule is separate from the digital release.
            verify_checksum(&base, &src, rel)?;
        }
    }
    Ok((files, manifests))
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
        let layer_sums = load_manifests(&src)?.map(|m| m.all);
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
