mod support;
use serde_json::json;
use std::{
    fs,
    os::unix::fs::{MetadataExt, PermissionsExt},
    path::PathBuf,
};
use support::*;

#[test]
fn snapshot_pin_precedes_plan_and_downloads() {
    let h = Home::new();
    let snap = h.snapshot(1, false);
    let digest = hash(serde_json::to_vec(&snap).unwrap());
    let events = h.run(&["install", "--expected-snapshot", &digest], true);
    assert_eq!(events.last().unwrap()["snapshot_digest"], digest);
    let active = h.path("state/active/cli.json");
    let before = fs::read(&active).unwrap();
    h.snapshot(2, false);
    fs::rename(h.path("data/objects/sha256"), h.path("backup")).unwrap();
    for op in ["install", "resolve", "fetch"] {
        let events = h.run(&[op, "--expected-snapshot", &digest], false);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0]["event"], "error");
        assert_eq!(events[0]["code"], "SNAPSHOT_MISMATCH");
        assert_eq!(events[0]["previous_active_preserved"], true);
        assert_eq!(events[0]["previous_active_state"], "preserved");
    }
    let invalid = h.run(&["install", "--expected-snapshot", "bad"], false);
    assert!(invalid[0]["message"]
        .as_str()
        .unwrap()
        .contains("invalid sha256"));
    assert_eq!(before, fs::read(active).unwrap());
    assert_eq!(
        fs::read_dir(h.path("data/objects/sha256")).unwrap().count(),
        0
    );
}

#[test]
fn pdk_pin_requires_the_current_binding() {
    let h = Home::new();
    h.snapshot(1, false);
    h.run(&["install", "--pdk-profile", "lite"], true);
    let active = h.path("state/active/cli.json");
    let before = fs::read(&active).unwrap();
    let ptr: serde_json::Value = serde_json::from_slice(&before).unwrap();
    let add = |id: &str, ok| h.run(&["pdk", "add", "standard", "--expected-binding", id], ok);
    let events = add(&"0".repeat(64), false);
    assert_eq!(events.len(), 1);
    assert_eq!(events[0]["event"], "error");
    assert_eq!(events[0]["code"], "BINDING_MISMATCH");
    assert_eq!(events[0]["previous_active_preserved"], true);
    assert_eq!(events[0]["previous_active_state"], "preserved");
    assert!(add("bad", false)[0]["message"]
        .as_str()
        .unwrap()
        .contains("invalid sha256"));
    assert_eq!(before, fs::read(&active).unwrap());
    let events = add(ptr["binding"].as_str().unwrap(), true);
    assert_eq!(events.last().unwrap()["pdk_profile"], "ics55-9t-standard");
    assert_ne!(before, fs::read(active).unwrap());
}

#[test]
fn pdk_pin_rechecks_after_concurrent_activation() {
    use std::{
        io::{BufRead, BufReader},
        process::Stdio,
    };

    let h = Home::new();
    h.snapshot(1, false);
    let active = h.path("state/active/cli.json");
    h.run(&["install", "--pdk-profile", "full"], true);
    let replacement = fs::read(&active).unwrap();
    h.run(&["install", "--pdk-profile", "lite"], true);
    let ptr: serde_json::Value = serde_json::from_slice(&fs::read(&active).unwrap()).unwrap();

    // Hold the activation lock until the child has planned against the lite binding.
    let lock = fs::OpenOptions::new()
        .write(true)
        .open(h.path("state/locks/active-cli.lock"))
        .unwrap();
    fs2::FileExt::lock_exclusive(&lock).unwrap();
    let mut child = h
        .cmd()
        .args([
            "--json",
            "pdk",
            "add",
            "standard",
            "--expected-binding",
            ptr["binding"].as_str().unwrap(),
        ])
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let mut events = BufReader::new(child.stdout.take().unwrap())
        .lines()
        .map(|line| serde_json::from_str::<serde_json::Value>(&line.unwrap()).unwrap());
    assert_eq!(events.next().unwrap()["event"], "plan");
    fs::write(&active, &replacement).unwrap();
    drop(lock);
    let error = events.last().unwrap();
    assert!(!child.wait().unwrap().success());
    assert_eq!(error["code"], "BINDING_MISMATCH");
    assert_eq!(error["previous_active_preserved"], true);
    assert_eq!(error["previous_active_state"], "preserved");
    assert_eq!(fs::read(active).unwrap(), replacement);
}

#[test]
fn signed_channel_rollback_expiry_revocation_and_role_isolation() {
    let home = Home::new();
    let mut p = json!({"channel":"alpha","version":2,"published_at":"2026-01-01T00:00:00Z","expires_at":"2099-01-01T00:00:00Z","min_ecosup_version":"0.1.0","latest":{}});
    home.verify(sign("channel", p.clone(), "stable", 1), true);
    home.verify(sign("channel", p.clone(), "nightly", 2), false);
    home.verify(sign("channel", p.clone(), "mirrors", 3), false);
    let mut altered = sign("channel", p.clone(), "stable", 1);
    altered["payload"]["version"] = json!(4);
    home.verify(altered, false);
    p["version"] = json!(1);
    home.verify(sign("channel", p.clone(), "stable", 1), false);
    p["version"] = json!(3);
    let mut expired = p.clone();
    expired["expires_at"] = json!("2020-01-01T00:00:00Z");
    home.verify(sign("channel", expired, "stable", 1), false);
    let mut revoked = root();
    revoked["revoked_key_ids"] = json!(["stable"]);
    revoked["version"] = json!(1);
    revoked["expires_at"] = json!("2099-01-01T00:00:00Z");
    home.verify(sign("root", revoked, "root", 4), true);
    home.verify(sign("channel", p.clone(), "stable", 1), false);
    p["channel"] = json!("nightly");
    home.verify(sign("channel", p, "nightly", 2), true);
}
#[test]
fn profile_self_check_failure_preserves_active_ndjson_and_lease() {
    let h = Home::new();
    h.snapshot(1, false);
    let events = h.run(&["install", "--channel", "stable"], true);
    assert_eq!(events[0]["event"], "plan");
    assert_eq!(events[0]["download_bytes"], 0);
    assert!(events[0]["required_disk_bytes"].as_u64().unwrap() >= 6 << 30);
    let good = events.last().unwrap();
    assert_eq!(good["event"], "complete");
    assert_eq!(good["pdk_profile"], "ics55-9t-standard");
    assert_eq!(good["env"].as_object().unwrap().len(), 8);
    assert_eq!(good["with_agent"], false);
    assert_eq!(good["with_cpu_sim"], false);
    for id in [
        "ecos-agent",
        "ecc-fe",
        "slang",
        "verilator",
        "riscv-toolchain",
    ] {
        assert!(good["trees"].get(id).is_none());
    }
    let out = h
        .cmd()
        .env("ECOS_AGENT_BIN", "stale")
        .env("ECOS_FE_CLI", "stale")
        .env("ECOS_ECC_BIN", "stale")
        .args([
            "exec",
            "--",
            "sh",
            "-c",
            r#"test -x "$ECOS_ECC_BIN" && test -z "$ECOS_AGENT_BIN$ECOS_FE_CLI""#,
        ])
        .status()
        .unwrap();
    assert!(out.success());
    let active = h.path("state/active/cli.json");
    let before = fs::read(&active).unwrap();
    h.snapshot(2, true);
    let failed = h.run(&["install"], false);
    let error = failed.last().unwrap();
    assert_eq!(error["event"], "error");
    assert_eq!(error["code"], "SELF_CHECK_FAILED");
    assert_eq!(error["previous_active_preserved"], true);
    assert_eq!(before, fs::read(active).unwrap());
    let out = h.cmd().args(["exec", "--", "ecc", "env"]).output().unwrap();
    assert!(String::from_utf8(out.stdout)
        .unwrap()
        .contains(good["snapshot_digest"].as_str().unwrap()));
    h.run(&["install", "--version", "v1", "--profile", "studio"], true);
    let id = good["snapshot_digest"].as_str().unwrap();
    let check=h.cmd().args(["exec","--snapshot",id,"--","sh","-c",r#"test -f "$ECOS_HOME"/state/leases/*.json && test "$ECC_PDK_ROOT" = "$CHIPCOMPILER_ICS55_PDK_ROOT""#]).status().unwrap();
    assert!(check.success());
    assert_eq!(fs::read_dir(h.path("state/leases")).unwrap().count(), 0);
}
#[test]
fn cross_commit_inode_reuse_and_pollution_rebuilds_every_view() {
    let h = Home::new();
    h.snapshot(1, false);
    let a = h.run(&["install"], true).pop().unwrap();
    h.snapshot(2, false);
    let b = h.run(&["install"], true).pop().unwrap();
    let path =
        |r: &serde_json::Value| PathBuf::from(r["pdk_root"].as_str().unwrap()).join("IP/a.lib");
    let (first, second) = (path(&a), path(&b));
    assert_ne!(first, second);
    let tree = h
        .path("data/trees")
        .join(b["trees"]["pdk_pkg:ics55-9t-nldm-core"].as_str().unwrap())
        .join("IP/a.lib");
    let inode = |p: &PathBuf| fs::metadata(p).unwrap().ino();
    let old = inode(&tree);
    if inode(&first) != old {
        // On CoW filesystems exercise the same pollution scenario using explicit test links.
        for p in [&first, &second] {
            fs::set_permissions(p.parent().unwrap(), fs::Permissions::from_mode(0o755)).unwrap();
            fs::remove_file(p).unwrap();
            fs::hard_link(&tree, p).unwrap();
        }
    }
    assert_eq!(inode(&first), inode(&second));
    fs::set_permissions(&first, fs::Permissions::from_mode(0o644)).unwrap();
    fs::write(&first, "x").unwrap();
    h.run(&["doctor", "--verify-integrity"], false);
    let report = h.run(&["doctor", "--repair"], true).pop().unwrap();
    assert_eq!(report["rebuilt_views"].as_array().unwrap().len(), 2);
    for p in [&tree, &first, &second] {
        assert_ne!(inode(p), old);
        assert_eq!(fs::read_to_string(p).unwrap(), "a");
    }
    assert!(h.path("data/quarantine").exists());
    h.run(&["doctor", "--verify-integrity"], true);
}
#[test]
fn upgrades_preserve_minimal_and_incremental_pdk_choices() {
    let h = Home::new();
    h.snapshot(1, false);
    h.run(&["install", "--ecc-only"], true);
    h.snapshot(2, false);
    let r = h.run(&["install"], true).pop().unwrap();
    assert_eq!(r["trees"].as_object().unwrap().len(), 1);
    h.run(
        &["install", "--with-toolchain", "--pdk-profile", "lite"],
        true,
    );
    let root = |tier: &str| {
        PathBuf::from(
            h.run(&["pdk", "add", tier], true).pop().unwrap()["pdk_root"]
                .as_str()
                .unwrap(),
        )
    };
    assert!(root("standard").join("IP/b.lib").exists());
    assert!(root("extra").join("IP/c.lib").exists());
    assert!(root("ccs").join("IP/d.lib").exists());
    assert!(root("lite").join("IP/c.lib").exists());
    h.run(&["pdk", "status"], true);
    h.run(&["list", "--all"], true);
}
#[test]
fn split_manifests_verify_managed_layers_and_ccs_addition() {
    let h = Home::new();
    h.snapshot_with_manifests(1, false, true);
    let install = h.run(&["install"], true).pop().unwrap();
    let standard = PathBuf::from(install["pdk_root"].as_str().unwrap());
    assert_eq!(
        fs::read_to_string(standard.join("IP/chip.gds")).unwrap(),
        "chip"
    );
    assert_eq!(fs::read_to_string(standard.join("IP/a.lib")).unwrap(), "a");
    assert!(!standard.join("IP/d.lib").exists());

    let add = h.run(&["pdk", "add", "ccs"], true).pop().unwrap();
    let combined = PathBuf::from(add["pdk_root"].as_str().unwrap());
    assert_eq!(fs::read_to_string(combined.join("IP/b.lib")).unwrap(), "b");
    assert_eq!(fs::read_to_string(combined.join("IP/d.lib")).unwrap(), "d");
    h.run(&["doctor", "--verify-integrity"], true);
}

#[test]
fn split_manifests_reject_inconsistent_managed_layers() {
    for (layer, name) in [
        ("gds", "chip.gds"),
        ("nldm-core", "a.lib"),
        ("ccs-hvt-ss", "d.lib"),
    ] {
        let h = Home::new();
        let mut snap = h.snapshot_with_manifests(1, false, true);
        let file = format!("IP/{name}");
        snap["components"][format!("pdk_pkg:ics55-9t-{layer}")] =
            h.component(true, &[(&file, "tampered")]);
        h.publish(2, &snap);
        let error = if layer.starts_with("ccs-") {
            h.run(&["install"], true);
            h.run(&["pdk", "add", "ccs"], false)
        } else {
            h.run(&["install"], false)
        }
        .pop()
        .unwrap();
        assert_eq!(error["code"], "SHA_MISMATCH");
        assert!(error["message"].as_str().unwrap().contains(&file));
    }
}

#[test]
fn external_split_manifests_verify_import_and_shared_install() {
    let h = Home::new();
    h.snapshot(1, false);
    let root = h.path("team");
    fs::create_dir_all(root.join("IP")).unwrap();
    fs::create_dir(root.join("sha256")).unwrap();
    fs::write(root.join("VERSION"), "ics55-v2").unwrap();
    fs::write(root.join("IP/a.lib"), "a").unwrap();
    let base = root.join("sha256/release-files.sha256");
    let ccs = root.join("sha256/release-ccs-lib-files.sha256");
    let file = root.join("IP/basic_ccs.lib");
    fs::write(&base, format!("{}  IP/a.lib\n", hash("a"))).unwrap();
    let path = root.to_str().unwrap();
    let import = ["pdk", "import", path];
    let shared = ["install", "--shared-pdk", path];
    h.run(&import, true);
    fs::write(&file, "ccs").unwrap();
    assert_eq!(
        h.run(&import, false).last().unwrap()["code"],
        "SHA_MISMATCH"
    );
    fs::write(&ccs, format!("{}  IP/basic_ccs.lib\n", hash("ccs"))).unwrap();
    h.run(&import, true);
    let receipt = h.run(&shared, true).pop().unwrap();
    assert_eq!(receipt["pdk_root"], path);
    assert_eq!(receipt["ownership"], "shared-readonly");

    fs::write(&file, "tampered").unwrap();
    for args in [import, shared] {
        assert_eq!(h.run(&args, false).last().unwrap()["code"], "SHA_MISMATCH");
    }
    fs::write(&file, "ccs").unwrap();
    let reject = |expected: &str| {
        let error = h.run(&import, false).pop().unwrap();
        assert!(
            error["message"].as_str().unwrap().contains(expected),
            "{error}"
        );
    };
    let legacy = root.join("release-files.sha256");
    fs::copy(&base, &legacy).unwrap();
    reject("ambiguous PDK manifests");
    fs::remove_file(legacy).unwrap();
    fs::copy(&base, &ccs).unwrap();
    reject("duplicate PDK file");
    fs::remove_file(base).unwrap();
    reject("missing sha256/release-files.sha256");
}

#[test]
fn copy_mode_and_appimage_seed_survive_unmount() {
    let h = Home::new();
    let s = h.snapshot(1, false);
    let sha = s["components"]["ecc-sizer"]["archive_sha256"]
        .as_str()
        .unwrap();
    fs::remove_file(h.path(&format!("data/objects/sha256/{sha}/archive.tar"))).unwrap();
    let seed = h.path(".mount_123/sizer/bin/Sizer");
    fs::create_dir_all(seed.parent().unwrap()).unwrap();
    fs::write(&seed, "#!/bin/sh\nexit 0\n").unwrap();
    fs::set_permissions(&seed, fs::Permissions::from_mode(0o755)).unwrap();
    let source = format!("ecc-sizer={}", h.path(".mount_123/sizer").display());
    let r = h
        .run(
            &[
                "install",
                "--profile",
                "studio",
                "--seed",
                &source,
                "--materialize=copy",
            ],
            true,
        )
        .pop()
        .unwrap();
    assert!(!r.to_string().contains(".mount_"));
    fs::remove_file(seed).unwrap();
    let file = PathBuf::from(r["pdk_root"].as_str().unwrap()).join("IP/a.lib");
    let tree = h
        .path("data/trees")
        .join(r["trees"]["pdk_pkg:ics55-9t-nldm-core"].as_str().unwrap())
        .join("IP/a.lib");
    assert_ne!(
        file.metadata().unwrap().ino(),
        tree.metadata().unwrap().ino()
    );
    let cli = h.run(&["install"], true).pop().unwrap();
    assert_eq!(cli["trees"], r["trees"]);
    assert_eq!(cli["pdk_root"], r["pdk_root"]);
    assert_ne!(cli["profile"], r["profile"]);
}
#[test]
fn legacy_discovery_and_external_readonly_ownership() {
    let h = Home::new();
    let receipt = h.path(".config/ecc/ecc-receipt.json");
    save(&receipt, &json!({"pdk_root":"old"}));
    let before = receipt.metadata().unwrap().mtime();
    for dir in ["ecc", "ecos-studio"] {
        fs::create_dir_all(h.path(".local/share").join(dir)).unwrap();
    }
    let r = h.run(&["list"], true).pop().unwrap();
    assert_eq!(r["legacy"].as_array().unwrap().len(), 3);
    assert_eq!(before, receipt.metadata().unwrap().mtime());
    h.snapshot(1, false);
    let shared = h.path("team");
    fs::create_dir_all(shared.join("IP")).unwrap();
    fs::write(shared.join("VERSION"), "ics55-v2").unwrap();
    fs::write(shared.join("IP/a.lib"), "a").unwrap();
    fs::write(
        shared.join("release-files.sha256"),
        format!("{}  IP/a.lib\n", hash("a")),
    )
    .unwrap();
    let path = shared.to_str().unwrap();
    h.run(&["pdk", "import", path], true);
    let r = h
        .run(&["install", "--shared-pdk", path], true)
        .pop()
        .unwrap();
    assert_eq!(r["ownership"], "shared-readonly");
    assert_eq!(r["pdk_root"], path);
    h.run(&["doctor", "--repair"], true);
    assert_eq!(fs::read_dir(&shared).unwrap().count(), 3);
    assert_eq!(shared.join("IP/a.lib").metadata().unwrap().nlink(), 1);
}

#[test]
fn legacy_seven_package_mapping_and_space_guard() {
    let h = Home::new();
    let mut snap = h.snapshot(1, false);
    snap["pdk_profiles"] = json!({});
    let components = snap["components"].as_object_mut().unwrap();
    components.retain(|id, _| !id.starts_with("pdk_pkg:ics55-9t-"));
    for vt in ["HVT", "LVT", "SVT"] {
        for kind in ["liberty_nldm", "gds"] {
            components.insert(
                format!("pdk_pkg:ICsprout55_SC9T_BASIC_{vt}_{kind}"),
                h.component(true, &[("test", vt)]),
            );
        }
    }
    components.insert(
        "pdk_pkg:ICsprout_55LLULP1225_IO_0901_gds".into(),
        h.component(true, &[("file", "IO")]),
    );
    h.publish(2, &snap);
    let plan = h.run(&["resolve"], true).pop().unwrap();
    assert_eq!(plan["pdk_profile"], "ics55-9t-full");
    assert_eq!(plan["components"].as_array().unwrap().len(), 12);
    assert!(plan["required_disk_bytes"].as_u64().unwrap() >= 15 << 30);
    snap["components"]["ecc"]["unpacked_size"] = json!(1u64 << 52);
    h.publish(3, &snap);
    let events = h.run(&["install"], false);
    assert_eq!(events[0]["disk_ok"], false);
    assert_eq!(events.last().unwrap()["code"], "INSUFFICIENT_DISK");
    assert!(!h.path("state/active/cli.json").exists());
}
#[test]
fn upstream_file_digest_required_even_for_signed_archive() {
    let h = Home::new();
    let mut snap = h.snapshot(1, false);
    snap["components"]["pdk_pkg:ics55-9t-nldm-core"] =
        h.component(true, &[("IP/a.lib", "tampered")]);
    h.publish(2, &snap);
    let err = h.run(&["install"], false).pop().unwrap();
    assert_eq!(err["code"], "SHA_MISMATCH");
    assert!(!h.path("state/active/cli.json").exists());
}
#[test]
fn explicit_snapshot_survives_upgrade_and_ecc_only_clears_inherited_roots() {
    let h = Home::new();
    h.snapshot(1, false);
    let old = h.run(&["install", "--ecc-only"], true).pop().unwrap();
    h.snapshot(2, false);
    h.run(&["install", "--with-toolchain"], true);
    let id = old["snapshot_digest"].as_str().unwrap();
    assert!(h.cmd().env("ECC_PDK_ROOT","leak").env("CHIPCOMPILER_ECC_SIZER_ROOT","leak")
        .args(["exec","--snapshot",id,"--","sh","-c",r#"test -z "$ECC_PDK_ROOT$CHIPCOMPILER_ECC_SIZER_ROOT" && test "$ECOS_SNAPSHOT_DIGEST" = "$1""#,"sh",id])
        .status().unwrap().success());
}

#[test]
fn agent_binds_tools_and_excludes_cpu_sim() {
    let h = Home::new();
    let snap = h.snapshot(1, false);
    let sha = snap["components"]["riscv-toolchain"]["archive_sha256"]
        .as_str()
        .unwrap();
    fs::remove_file(h.path(&format!("data/objects/sha256/{sha}/archive.tar"))).unwrap();
    let r = h.run(&["install", "--with-agent"], true).pop().unwrap();
    assert_eq!(r["with_agent"], true);
    assert_eq!(r["with_cpu_sim"], false);
    for id in snap["suites"]["frontend_cpu_sim"].as_array().unwrap() {
        assert!(r["trees"].get(id.as_str().unwrap()).is_none());
    }
    let out = h
        .cmd()
        .args(["exec", "--", "ecos-agent", "probe", "--json"])
        .output()
        .unwrap();
    assert!(out.status.success());
    assert_eq!(
        serde_json::from_slice::<serde_json::Value>(&out.stdout).unwrap(),
        probe()
    );
    assert!(h
        .cmd()
        .args(["exec", "--", "ecc-fe", "--version"])
        .status()
        .unwrap()
        .success());
}

#[test]
fn agent_upgrade_only_needs_the_four_new_archives() {
    let h = Home::new();
    let snap = h.snapshot(1, false);
    let old = h.run(&["install"], true).pop().unwrap();
    // Leave only extracted trees. The plan must reuse all backend and PDK layers.
    let cache = h.path("data/objects/sha256");
    let backup = h.path("archives");
    fs::rename(&cache, &backup).unwrap();
    let plan = h.run(&["resolve", "--with-agent"], true).pop().unwrap();
    let delta = ["ecc-fe", "ecos-agent", "slang", "verilator"];
    let downloads: Vec<_> = plan["components"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|item| item["action"] == "download")
        .map(|item| item["id"].as_str().unwrap())
        .collect();
    assert_eq!(downloads, delta);
    let mut bytes = 0;
    fs::create_dir_all(&cache).unwrap();
    for id in delta {
        let component = &snap["components"][id];
        bytes += component["size"].as_u64().unwrap();
        let sha = component["archive_sha256"].as_str().unwrap();
        fs::rename(backup.join(sha), cache.join(sha)).unwrap();
    }
    assert_eq!(plan["download_bytes"], bytes);
    let new = h.run(&["install", "--with-agent"], true).pop().unwrap();
    assert_eq!(old["pdk_root"], new["pdk_root"]);
    for (id, tree) in old["trees"].as_object().unwrap() {
        assert_eq!(tree, &new["trees"][id]);
    }
}

#[test]
fn invalid_agent_probe_keeps_previous_binding() {
    let h = Home::new();
    let mut snap = h.snapshot(1, false);
    h.run(&["install"], true);
    let active = h.path("state/active/cli.json");
    let before = fs::read(&active).unwrap();
    let mut version = 1;
    let mut reject = |output: String, major: u64| {
        version += 1;
        snap["components"]["ecos-agent"] = h.agent(&output);
        snap["compatibility"]["ecos_agent_contract_major"] = json!(major);
        h.publish(version, &snap);
        let err = h.run(&["install", "--with-agent"], false).pop().unwrap();
        assert_eq!(err["code"], "SELF_CHECK_FAILED", "{err}");
        assert_eq!(before, fs::read(&active).unwrap());
    };
    for (key, bad) in [
        ("backendAvailable", json!(false)),
        ("frontendAvailable", json!(false)),
        ("contractMajor", json!(2)),
        ("schemaVersion", json!(2)),
        ("serverName", json!("other")),
        ("contractDigest", json!("x".repeat(64))),
    ] {
        let mut value = probe();
        value[key] = bad;
        reject(value.to_string(), 1);
    }
    reject(probe().to_string(), 2);
    reject("invalid".to_string(), 1);
    reject(format!("{:<16383}", probe().to_string()), 1);
}

#[test]
fn cpu_sim_is_independent_and_both_options_survive_upgrades() {
    let h = Home::new();
    let snap = h.snapshot(1, false);
    let sim = h.run(&["install", "--with-cpu-sim"], true).pop().unwrap();
    assert!(sim["trees"].get("ecos-agent").is_none());
    h.run(&["install", "--ecc-only"], true);
    let r = h
        .run(&["install", "--with-agent", "--with-cpu-sim"], true)
        .pop()
        .unwrap();
    assert!(r["trees"]["ecos-agent"].is_string());
    for id in snap["suites"]["frontend_cpu_sim"].as_array().unwrap() {
        assert!(r["trees"][id.as_str().unwrap()].is_string());
    }
    assert!(h
        .cmd()
        .args(["exec", "--", "riscv-gcc", "--version"])
        .status()
        .unwrap()
        .success());
    h.snapshot(2, false);
    let next = h.run(&["install"], true).pop().unwrap();
    assert_eq!(next["with_cpu_sim"], true);
    assert_eq!(next["with_agent"], true);
    let minimal = h.run(&["install", "--ecc-only"], true).pop().unwrap();
    assert_eq!(minimal["trees"].as_object().unwrap().len(), 1);
    for flag in ["--with-agent", "--with-cpu-sim"] {
        h.run(&["install", "--ecc-only", flag], false);
    }
}

#[test]
fn legacy_binding_and_snapshot_remain_usable_without_agent_suites() {
    let h = Home::new();
    let mut snap = h.snapshot(1, false);
    for suite in ["studio_agent", "frontend_cpu_sim"] {
        snap["suites"].as_object_mut().unwrap().remove(suite);
    }
    h.publish(2, &snap);
    h.run(&["install"], true);

    // Recreate the binding format used before the option flags and ECOS_ECC_BIN.
    let active = h.path("state/active/cli.json");
    let mut ptr: serde_json::Value = serde_json::from_slice(&fs::read(&active).unwrap()).unwrap();
    let binding = |id: &str| h.path(&format!("state/bindings/{id}.json"));
    let mut old: serde_json::Value =
        serde_json::from_slice(&fs::read(binding(ptr["binding"].as_str().unwrap())).unwrap())
            .unwrap();
    for key in ["with_agent", "with_cpu_sim"] {
        old.as_object_mut().unwrap().remove(key);
    }
    old["env"].as_object_mut().unwrap().remove("ECOS_ECC_BIN");
    let id = hash(serde_json::to_vec(&old).unwrap());
    save(&binding(&id), &old);
    ptr["binding"] = json!(id);
    save(&active, &ptr);
    let r = h.run(&["pdk", "status"], true).pop().unwrap();
    assert_eq!(r["with_agent"], false);
    assert_eq!(r["with_cpu_sim"], false);
    assert!(h
        .cmd()
        .args(["exec", "--", "ecc", "version", "--json"])
        .output()
        .unwrap()
        .status
        .success());
    for (flag, suite) in [
        ("--with-agent", "studio_agent"),
        ("--with-cpu-sim", "frontend_cpu_sim"),
    ] {
        let err = h.run(&["install", flag], false).pop().unwrap();
        assert!(err["message"].as_str().unwrap().contains(suite));
    }
    h.run(&["install"], true);
}

#[test]
fn failed_pins_without_an_active_profile_report_absent() {
    let h = Home::new();
    h.snapshot(1, false);
    let bad = "0".repeat(64);
    for (args, code) in [
        (
            vec!["install", "--expected-snapshot", &bad],
            "SNAPSHOT_MISMATCH",
        ),
        (
            vec!["pdk", "add", "standard", "--expected-binding", &bad],
            "BINDING_MISMATCH",
        ),
    ] {
        let events = h.run(&args, false);
        assert_eq!(events[0]["code"], code);
        assert_eq!(events[0]["previous_active_state"], "absent");
        assert_eq!(events[0]["previous_active_preserved"], false);
    }
}

#[test]
fn exec_exports_only_selected_simulation_resources() {
    let h = Home::new();
    let mut snap = h.snapshot(1, false);
    let script = "#!/bin/sh\nexit 0\n";
    snap["components"]["verilator"] = h.component(
        false,
        &[
            ("bin/verilator", script),
            ("share/verilator/include/file.h", ""),
        ],
    );
    snap["components"]["riscv-toolchain"] = h.component(
        false,
        &[
            ("bin/riscv64-elf-gcc", script),
            ("bin/riscv32-unknown-elf-gcc/subdir", ""),
            ("bin/riscv-gcc-ar", script),
        ],
    );
    h.publish(2, &snap);
    let keys = [
        "VERILATOR_ROOT",
        "RISCV",
        "RISCV_TOOLCHAIN",
        "RISCV_PREFIX",
        "ECOS_FE_RESOURCE_ROOTS",
        "ECOS_FE_SOC_ROOT",
    ];
    let environment = || {
        let out = h
            .cmd()
            .envs(keys.map(|k| (k, "host")))
            .args(["exec", "--", "env"])
            .output()
            .unwrap();
        assert!(out.status.success());
        String::from_utf8(out.stdout)
            .unwrap()
            .lines()
            .filter_map(|l| l.split_once('='))
            .filter(|(key, _)| keys.contains(key))
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect::<std::collections::BTreeMap<_, _>>()
    };
    let record = h
        .run(&["install", "--with-agent", "--with-cpu-sim"], true)
        .pop()
        .unwrap();
    let root = |name: &str| {
        h.path("data/trees")
            .join(record["trees"][name].as_str().unwrap())
            .display()
            .to_string()
    };
    let env = environment();
    assert_eq!(
        env["VERILATOR_ROOT"],
        format!("{}/share/verilator", root("verilator"))
    );
    assert_eq!(env["RISCV"], root("riscv-toolchain"));
    assert_eq!(env["RISCV_TOOLCHAIN"], env["RISCV"]);
    assert_eq!(env["RISCV_PREFIX"], "riscv64-elf-");
    assert_eq!(env["ECOS_FE_SOC_ROOT"], root("ecc-fe-soc-ysyx-am"));
    assert_eq!(
        env["ECOS_FE_RESOURCE_ROOTS"],
        [
            "ecc-fe-cpu-rtl",
            "ecc-fe-soc-ysyx-am",
            "ecc-fe-difftest-ref",
            "ecc-fe-examples"
        ]
        .map(root)
        .join(":")
    );
    h.run(&["install", "--ecc-only"], true);
    assert!(environment().is_empty());
    snap["components"]["riscv-toolchain"] = h.component(false, &[("bin/riscv64-elf-g++", script)]);
    h.publish(3, &snap);
    h.run(&["install", "--with-cpu-sim"], true);
    assert_eq!(environment()["RISCV_PREFIX"], "riscv64-unknown-elf-");
}
