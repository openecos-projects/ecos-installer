use crate::{config::Config, contract::Snapshot, profile::Record};
use anyhow::{ensure, Context, Result};
use serde_json::{json, Value};
use std::{
    env,
    ffi::{OsStr, OsString},
    path::PathBuf,
    process::{Command, Stdio},
};

fn command(cfg: &Config, r: &Record, cmd: &OsStr) -> Result<Command> {
    let mut paths = Vec::new();
    for name in ["ecc", "yosys", "ecc-sizer", "kepler-formal"] {
        if let Some(h) = r.trees.get(name) {
            let tree = cfg.data.join("trees").join(h);
            if name == "ecc" && tree.join("ecc/ecc").is_file() {
                paths.push(tree.join("ecc"));
            }
            paths.push(tree.clone());
            paths.push(tree.join("bin"));
        }
    }
    let exe = if cmd == "ecc" {
        paths
            .iter()
            .take(2)
            .map(|dir| dir.join("ecc"))
            .find(|p| p.is_file())
            .context("missing ecc executable")?
    } else {
        PathBuf::from(cmd)
    };
    let mut c = Command::new(exe);
    if let Some(home) = &cfg.opt.ecos_home {
        c.env("ECOS_HOME", home.canonicalize()?);
    }
    for key in [
        "CHIPCOMPILER_ECC_SIZER_ROOT",
        "CHIPCOMPILER_OSS_CAD_DIR",
        "CHIPCOMPILER_KEPLER_FORMAL_ROOT",
        "ECC_PDK_ROOT",
        "CHIPCOMPILER_ICS55_PDK_ROOT",
        "LD_LIBRARY_PATH",
        "LD_PRELOAD",
        "PYTHONHOME",
        "PYTHONPATH",
        "ECOS_ECC_BIN_DIR",
    ] {
        c.env_remove(key);
    }
    if cfg.opt.offline || cfg.opt.mirror != "auto" {
        c.env("ECC_OFFLINE", "1");
    }
    paths.extend([PathBuf::from("/usr/bin"), PathBuf::from("/bin")]);
    if let Some(path) = env::var_os("PATH") {
        paths.extend(
            env::split_paths(&path).filter(|p| p.is_absolute() && !p.starts_with(&cfg.data)),
        );
    }
    c.envs(&r.env).env("PATH", env::join_paths(paths)?);
    Ok(c)
}
pub fn run(cfg: &Config, r: &Record, cmd: &[OsString]) -> Result<i32> {
    let _lease = cfg
        .lease(json!({"pid":std::process::id(),"snapshot_digest":r.snapshot_digest,"binding":r}))?;
    let mut c = command(cfg, r, &cmd[0])?;
    c.args(&cmd[1..]);
    if cfg.opt.json {
        c.stdout(Stdio::from(std::io::stderr()));
    }
    let status = c.status()?;
    let code = status.code().unwrap_or(1);
    if cfg.opt.json {
        cfg.emit("complete",json!({"ok":status.success(),"exit_code":code,"snapshot_digest":r.snapshot_digest,"env":r.env}));
    }
    Ok(code)
}
fn check(cfg: &Config, r: &Record, cmd: &str, args: &[&str]) -> Result<Vec<u8>> {
    let out = command(cfg, r, cmd.as_ref())?
        .env("ECC_OFFLINE", "1")
        .args(args)
        .output()
        .with_context(|| cmd.to_owned())?;
    ensure!(
        out.status.success(),
        "{cmd} {args:?}: {}",
        String::from_utf8_lossy(&out.stderr)
    );
    Ok(out.stdout)
}
pub fn self_check(cfg: &Config, r: &Record, snap: &Snapshot) -> Result<()> {
    cfg.stage("ecc", "self_check");
    let version: Value = serde_json::from_slice(&check(cfg, r, "ecc", &["version", "--json"])?)?;
    for (reported, expected) in [
        ("version", "ecc_version"),
        ("commit", "ecc_commit"),
        ("cli_protocol_version", "cli_protocol_version"),
        ("workspace_schema_version", "workspace_schema_version"),
        ("pdk_schema", "pdk_schema"),
    ] {
        ensure!(
            !version[reported].is_null() && version[reported] == snap.compatibility[expected],
            "ECC {reported} mismatch"
        );
    }
    ensure!(
        version["cli_protocol_version"] == 2,
        "unsupported ECC protocol"
    );
    if let Some(tier) = &r.pdk_profile {
        ensure!(
            version["supported_pdk_profiles"]
                .as_array()
                .is_some_and(|a| a.iter().any(|v| v == tier)),
            "unsupported PDK profile {tier}"
        );
        check(
            cfg,
            r,
            "ecc",
            &[
                "pdk",
                "verify",
                "--profile",
                tier.trim_start_matches("ics55-9t-"),
                "--root",
                r.pdk_root
                    .as_deref()
                    .and_then(|p| p.to_str())
                    .context("missing PDK root")?,
            ],
        )?;
    }
    if !r.ecc_only {
        for (id, options, arg) in [
            ("yosys", &["bin/yosys"][..], "-V"),
            (
                "ecc-sizer",
                &["bin/Sizer", "bin/ecc-sizer"][..],
                "--version",
            ),
            (
                "kepler-formal",
                &["kepler-formal", "bin/kepler-formal"][..],
                "--version",
            ),
        ] {
            let root = cfg
                .data
                .join("trees")
                .join(r.trees.get(id).with_context(|| format!("missing {id}"))?);
            let exe = options
                .iter()
                .map(|p| root.join(p))
                .find(|p| p.is_file())
                .with_context(|| format!("missing {id} executable"))?;
            check(cfg, r, exe.to_str().context("path")?, &[arg])?;
        }
    }
    Ok(())
}
