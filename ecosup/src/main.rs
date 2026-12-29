mod cli;
mod config;
mod contract;
mod crypto;
mod doctor;
mod downloader;
mod events;
mod exec;
mod gc;
mod install;
mod legacy;
mod materialize;
mod mirror;
mod pdk;
mod profile;
mod store;

use anyhow::{Context, Result};
use clap::Parser;
use cli::{Action, Cli, Product};
use config::Config;
use install::Mode;
use serde_json::{json, Value};

fn run(cfg: &Config, action: Action) -> Result<i32> {
    // Share the store throughout planning, download, self-check and activation.
    // Exec hands protection over to its lease before starting the child.
    let guard = if matches!(action, Action::Gc { .. }) {
        None
    } else {
        Some(cfg.use_store()?)
    };
    match action {
        Action::Gc {
            dry_run,
            keep_recent,
        } => gc::run(cfg, dry_run, keep_recent)?,
        Action::Resolve(t) => install::run(cfg, t, Mode::Resolve)?,
        Action::Fetch(t) => install::run(cfg, t, Mode::Fetch)?,
        Action::Install(t) => install::run(cfg, t, Mode::Install(None))?,
        Action::Pdk(op) => pdk::run(cfg, op)?,
        Action::List { all } => legacy::list(cfg, all)?,
        Action::Doctor {
            verify_integrity,
            repair,
        } => doctor::run(cfg, verify_integrity, repair)?,
        Action::Exec {
            profile,
            snapshot,
            binding,
            cmd,
        } => {
            let r = if let Some(id) = binding {
                profile::binding(cfg, &id)?
            } else if let Some(id) = snapshot {
                profile::pinned(cfg, &id)?
            } else {
                profile::active(cfg, profile.unwrap_or(Product::Cli))?
                    .context("no active profile")?
            };
            let _lease = cfg.lease(
                json!({"pid":std::process::id(),"snapshot_digest":r.snapshot_digest,"binding":r}),
            )?;
            drop(guard);
            return exec::run(cfg, &r, &cmd);
        }
        Action::VerifyManifest { file } => {
            let v: Value = store::read(&file).context("SIGNATURE_INVALID")?;
            let kind = v["kind"].as_str().context("SIGNATURE_INVALID: kind")?;
            let digest = crypto::verify(cfg, &v, kind, None)?;
            cfg.emit("complete", json!({"ok":true,"kind":kind,"digest":digest}));
        }
    }
    Ok(0)
}
fn main() {
    let args = Cli::try_parse().unwrap_or_else(|e| {
        if e.use_stderr()
            && std::env::args_os()
                .take_while(|x| x != "--")
                .any(|x| x == "--json")
        {
            events::error(true, &anyhow::anyhow!(e.to_string()));
            std::process::exit(2)
        }
        e.exit()
    });
    let json = args.global.json;
    let result = Config::new(args.global).and_then(|cfg| run(&cfg, args.command));
    match result {
        Ok(0) => (),
        Ok(code) => std::process::exit(code),
        Err(e) => {
            events::error(json, &e);
            std::process::exit(1);
        }
    }
}

#[cfg(test)]
mod http_tests;
