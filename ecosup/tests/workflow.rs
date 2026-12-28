mod support;
use serde_json::json;
use std::{
    fs,
    os::unix::fs::{symlink, MetadataExt, PermissionsExt},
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
    let gc = fs::File::open(h.path("state/locks/gc.lock")).unwrap();
    assert_eq!(
        fs2::FileExt::try_lock_exclusive(&gc).unwrap_err().kind(),
        std::io::ErrorKind::WouldBlock
    );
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
fn stale_channel_cannot_activate_after_concurrent_upgrade() {
    use std::{
        io::{BufRead, BufReader},
        process::Stdio,
    };

    let h = Home::new();
    let mut v2 = h.snapshot(1, false);
    let mut v1 = v2.clone();
    v1["release_tag"] = json!("v0.1.0-qa.1");
    let ecc = r#"#!/bin/sh
echo '{"schema_version":2,"version":"1","commit":"abc","cli_protocol_version":2,"workspace_schema_version":3,"pdk_schema":"ics55-v2","supported_pdk_profiles":["ics55-9t-lite"]}'
"#;
    v1["components"]["ecc"] = h.component(false, &[("ecc", ecc)]);
    h.publish(2026010101, &v1);

    // Block only V1's extraction, after channel verification but before activation.
    let tree = v1["components"]["ecc"]["tree_sha256"].as_str().unwrap();
    fs::create_dir_all(h.path("state/locks")).unwrap();
    let lock = fs::File::create(h.path(&format!("state/locks/tree-{tree}.lock"))).unwrap();
    fs2::FileExt::lock_exclusive(&lock).unwrap();
    let args = ["install", "--channel", "alpha", "--ecc-only"];
    let mut child = h
        .cmd()
        .arg("--json")
        .args(args)
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let mut events = BufReader::new(child.stdout.take().unwrap())
        .lines()
        .map(|line| serde_json::from_str::<serde_json::Value>(&line.unwrap()).unwrap());
    assert_eq!(events.next().unwrap()["event"], "plan");

    v2["release_tag"] = json!("v0.1.0-qa.conc2");
    h.publish(2026020401, &v2);
    let winner = h.run(&args, true).pop().unwrap();
    assert_eq!(winner["release_tag"], v2["release_tag"]);
    let domain = hash(serde_json::to_vec(&root()).unwrap());
    let trust = h.path(&format!("state/trust/{domain}/stable.json"));
    let high_water = fs::read(&trust).unwrap();
    let metadata: serde_json::Value = serde_json::from_slice(&high_water).unwrap();
    assert_eq!(metadata["version"], 2026020401);
    let active = h.path("state/active/cli.json");
    let before = fs::read(&active).unwrap();
    drop(lock);
    let error = events.last().unwrap();
    assert!(!child.wait().unwrap().success(), "{error}");
    assert_eq!(error["code"], "SIGNATURE_INVALID");
    assert_eq!(error["previous_active_state"], "replaced");
    assert_eq!(error["previous_active_preserved"], false);
    assert_eq!(fs::read(active).unwrap(), before);
    let binding = winner["binding"].as_str().unwrap();
    assert_eq!(
        fs::read(h.path("state/profiles/cli-stable.json")).unwrap(),
        fs::read(h.path(&format!("state/bindings/{binding}.json"))).unwrap()
    );
    assert_eq!(fs::read_dir(h.path("state/bindings")).unwrap().count(), 1);
    assert_eq!(fs::read_dir(h.path("state/leases")).unwrap().count(), 0);
    assert_eq!(fs::read(trust).unwrap(), high_water);
    for entry in fs::read_dir(h.path("state/locks")).unwrap() {
        let lock = fs::OpenOptions::new()
            .write(true)
            .open(entry.unwrap().path())
            .unwrap();
        fs2::FileExt::try_lock_exclusive(&lock).unwrap();
    }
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
    assert!(standard.join("IP/IO/liberty/io.lib").is_file());
    assert!(standard.join("model/hspice/model.lib").is_file());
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
        ("nldm-core", "IO/liberty/undeclared.lib"),
        ("nldm-core", "PLL/ics55_ecos_pll/lib/PLL_TOP_typ.lib"),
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
fn only_mainline_pdk_can_be_resolved_or_imported() {
    let h = Home::new();
    let mut snap = h.snapshot(1, false);
    snap["compatibility"]["pdk_schema"] = json!("unrelated");
    h.publish(2, &snap);
    assert!(h.run(&["resolve"], false)[0]["message"]
        .as_str()
        .unwrap()
        .contains("required ICS55 9T"));

    let root = h.path("team");
    fs::create_dir_all(root.join("sha256")).unwrap();
    fs::write(root.join("VERSION"), "unrelated").unwrap();
    fs::write(root.join("sha256/release-files.sha256"), "").unwrap();
    assert!(
        h.run(&["pdk", "import", root.to_str().unwrap()], false)[0]["message"]
            .as_str()
            .unwrap()
            .contains("expected ics55-v2")
    );
    assert!(!h.path("state/active/cli.json").exists());
}

#[test]
fn missing_pdk_version_reports_the_file_and_preserves_the_active_binding() {
    let h = Home::new();
    h.snapshot(1, false);
    h.run(&["install"], true);
    let active = h.path("state/active/cli.json");
    let before = fs::read(&active).unwrap();
    let root = h.path("team");
    fs::create_dir_all(&root).unwrap();
    let error = h
        .run(
            &["pdk", "import", "--shared-readonly", root.to_str().unwrap()],
            false,
        )
        .pop()
        .unwrap();
    let message = error["message"].as_str().unwrap();
    assert!(message.contains("VERSION") && message.contains("ics55-v2"));
    assert_eq!(error["previous_active_preserved"], true);
    assert_eq!(fs::read(active).unwrap(), before);
}

fn external_pdk(h: &Home) -> PathBuf {
    let root = h.path("team");
    fs::create_dir_all(root.join("IP/IO/liberty")).unwrap();
    fs::create_dir_all(root.join("model/spectre")).unwrap();
    fs::write(root.join("IP/IO/liberty/io.lib"), "io").unwrap();
    fs::write(root.join("model/spectre/model.lib"), "model").unwrap();
    fs::create_dir(root.join("sha256")).unwrap();
    fs::write(root.join("VERSION"), "ics55-v2").unwrap();
    fs::write(root.join("IP/a.lib"), "a").unwrap();
    let base = root.join("sha256/release-files.sha256");
    fs::write(
        base,
        format!(
            "{}  IP/a.lib\n{}  IP/IO/liberty/io.lib\n{}  model/spectre/model.lib\n",
            hash("a"),
            hash("io"),
            hash("model")
        ),
    )
    .unwrap();
    root
}

#[test]
fn external_split_manifests_verify_import_and_shared_install() {
    let h = Home::new();
    h.snapshot(1, false);
    let root = external_pdk(&h);
    let base = root.join("sha256/release-files.sha256");
    let ccs = root.join("sha256/release-ccs-lib-files.sha256");
    let file = root.join("IP/basic_ccs.lib");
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

const ANALOG: &str = "sha256/release-analog-files.sha256";
const ANALOG_FILES: [&str; 4] = [
    "virtuoso/cds.lib",
    "virtuoso/libInit.il",
    "pv/XRC/TYP/rules.C",
    "techfile/nxtgrd/ICsprout55_TYP.nxtgrd",
];

fn external_analog_pdk(h: &Home) -> PathBuf {
    let root = external_pdk(h);
    let mut sums = String::new();
    for name in ANALOG_FILES {
        let path = root.join(name);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, name).unwrap();
        sums.push_str(&format!("{}  {name}\n", hash(name)));
    }
    fs::write(root.join(ANALOG), sums).unwrap();
    for name in ["display.drf", "icsprout55.layermap", "techfile.tf"] {
        fs::write(root.join("techfile").join(name), name).unwrap();
        symlink(
            format!("../techfile/{name}"),
            root.join("virtuoso").join(name),
        )
        .unwrap();
    }
    root
}

#[test]
fn external_recursive_pdk_accepts_only_the_optional_pll_submodule() {
    let h = Home::new();
    h.snapshot(1, false);
    let root = external_analog_pdk(&h);
    let pll = root.join("IP/PLL/ics55_ecos_pll");
    for name in [
        "lib/PLL_TOP_min.lib",
        "lib/PLL_TOP_max.lib",
        "lib/PLL_TOP_typ.lib",
        "lef/PLL_TOP.lef",
        "cdl/PLL_TOP.cdl",
    ] {
        let file = pll.join(name);
        fs::create_dir_all(file.parent().unwrap()).unwrap();
        fs::write(file, name).unwrap();
    }
    let path = root.to_str().unwrap();
    let actions: [&[&str]; 3] = [
        &["pdk", "import", path],
        &["install", "--shared-pdk", path],
        &["doctor", "--verify-integrity"],
    ];
    for args in actions {
        h.run(args, true);
    }
    for name in [
        "IP/PLL/other.lib",
        "IP/PLL/ics55_ecos_pll_extra/other.gds",
        "IP/STD_cell/random.lib",
        "IP/IO/gds/random.gds",
        "IP/IO/liberty/random.lib",
        "model/hspice/random.lib",
        "techfile/random.lib",
    ] {
        let file = root.join(name);
        fs::create_dir_all(file.parent().unwrap()).unwrap();
        fs::write(&file, "unexpected").unwrap();
        for args in actions {
            let error = h.run(args, false).pop().unwrap();
            assert_eq!(error["code"], "SHA_MISMATCH");
            let message = error["message"].as_str().unwrap();
            assert!(message.contains("missing checksum") && message.contains(name));
        }
        fs::remove_file(file).unwrap();
    }

    let model = "model/spectre/model_wrapper1_spe.lib";
    fs::write(root.join(model), "tampered").unwrap();
    let error = h.run(actions[2], false).pop().unwrap();
    assert_eq!(
        error["message"],
        format!("SHA_MISMATCH upstream PDK file {model}")
    );
    fs::remove_file(root.join(model)).unwrap();

    // A checksum for a PLL file still takes precedence over the exception.
    let name = "IP/PLL/ics55_ecos_pll/lib/PLL_TOP_typ.lib";
    fs::write(
        root.join("sha256/release-ccs-lib-files.sha256"),
        format!("{}  {name}\n", hash("expected")),
    )
    .unwrap();
    let error = h.run(actions[2], false).pop().unwrap();
    assert_eq!(error["code"], "SHA_MISMATCH");
    assert!(error["message"].as_str().unwrap().contains(name));
}

#[test]
fn external_analog_checks_all_three_archives_on_import_install_and_doctor() {
    let h = Home::new();
    h.snapshot(1, false);
    let root = external_analog_pdk(&h);
    let path = root.to_str().unwrap();
    let import = ["pdk", "import", path];
    let shared = ["install", "--shared-pdk", path];
    let doctor = ["doctor", "--verify-integrity"];
    h.run(&import, true);
    h.run(&shared, true);
    h.run(&doctor, true);
    for name in ANALOG_FILES {
        fs::write(root.join(name), "tampered").unwrap();
        for args in [&import[..], &shared, &doctor] {
            let error = h.run(args, false).pop().unwrap();
            assert_eq!(error["code"], "SHA_MISMATCH");
            assert!(error["message"].as_str().unwrap().contains(name));
        }
        fs::write(root.join(name), name).unwrap();
    }
    fs::remove_file(root.join("virtuoso/cds.lib")).unwrap();
    let error = h.run(&doctor, false).pop().unwrap();
    assert_eq!(error["code"], "SHA_MISMATCH");
    assert!(error["message"]
        .as_str()
        .unwrap()
        .contains("virtuoso/cds.lib"));
}

#[test]
fn external_analog_requires_its_own_manifest_and_disjoint_paths() {
    let h = Home::new();
    let root = external_pdk(&h);
    let import = ["pdk", "import", root.to_str().unwrap()];
    let reject = |expected: &str| {
        let error = h.run(&import, false).pop().unwrap();
        assert!(
            error["message"].as_str().unwrap().contains(expected),
            "{error}"
        );
    };
    let analog = root.join(ANALOG);
    let base = root.join("sha256/release-files.sha256");
    let cds = format!("{}  virtuoso/cds.lib\n", hash("cds"));
    fs::write(&analog, &cds).unwrap();
    h.run(&import, true); // A digital-only checkout can ship the analog manifest.
    fs::create_dir(root.join("virtuoso")).unwrap();
    fs::write(root.join("virtuoso/cds.lib"), "cds").unwrap();
    h.run(&import, true);
    fs::remove_file(&analog).unwrap();
    reject("virtuoso/cds.lib");
    fs::write(&analog, "").unwrap();
    reject("virtuoso/cds.lib");
    for alias in ["./IP/a.lib", "IP//a.lib", "virtuoso/./cds.lib"] {
        fs::write(&analog, format!("{cds}{}  {alias}\n", hash("a"))).unwrap();
        reject("duplicate PDK file");
    }
    fs::write(
        &analog,
        format!("{cds}{}  virtuoso/../IP/a.lib\n", hash("a")),
    )
    .unwrap();
    reject("unsafe path");
    fs::write(&analog, "invalid  virtuoso/cds.lib\n").unwrap();
    reject("invalid sha256");
    fs::write(&analog, format!("{cds}{}  IP/other.lib\n", hash("other"))).unwrap();
    reject("IP/other.lib");
    fs::write(&analog, &cds).unwrap();
    for name in [
        "virtuoso/extra.lib",
        "pv/XRC/extra.gds",
        "techfile/nxtgrd/extra",
    ] {
        let file = root.join(name);
        fs::create_dir_all(file.parent().unwrap()).unwrap();
        fs::write(&file, "unlisted").unwrap();
        reject(name);
        fs::remove_file(file).unwrap();
    }
    fs::remove_file(analog).unwrap();
    fs::write(base, format!("{}  IP/a.lib\n{cds}", hash("a"))).unwrap();
    reject("virtuoso/cds.lib");
}

#[test]
fn external_analog_cannot_overlap_ccs_or_legacy_checksums() {
    let h = Home::new();
    let root = external_analog_pdk(&h);
    let import = ["pdk", "import", root.to_str().unwrap()];
    let base = root.join("sha256/release-files.sha256");
    let ccs = root.join("sha256/release-ccs-lib-files.sha256");
    let legacy = root.join("release-files.sha256");
    let cds = format!("{}  virtuoso/cds.lib\n", hash("virtuoso/cds.lib"));
    fs::write(&ccs, &cds).unwrap();
    let error = h.run(&import, false).pop().unwrap();
    assert!(error["message"]
        .as_str()
        .unwrap()
        .contains("duplicate PDK file"));
    fs::remove_file(ccs).unwrap();
    fs::rename(base, &legacy).unwrap();
    fs::write(legacy, format!("{}  IP/a.lib\n{cds}", hash("a"))).unwrap();
    let error = h.run(&import, false).pop().unwrap();
    assert!(error["message"]
        .as_str()
        .unwrap()
        .contains("duplicate PDK file"));
}

#[test]
fn external_pdk_only_accepts_the_upstream_relative_technology_links() {
    let h = Home::new();
    let root = external_analog_pdk(&h);
    let import = ["pdk", "import", root.to_str().unwrap()];
    let link = root.join("virtuoso/display.drf");
    let target = root.join("techfile/display.drf");
    fs::remove_file(&link).unwrap();
    fs::copy(&target, &link).unwrap();
    h.run(&import, false);
    fs::remove_file(&link).unwrap();
    for wrong in [
        target.to_str().unwrap(),
        "../techfile/techfile.tf",
        "../techfile/./display.drf",
        "../../root.json",
    ] {
        symlink(wrong, &link).unwrap();
        h.run(&import, false);
        fs::remove_file(&link).unwrap();
    }
    symlink("../techfile/display.drf", &link).unwrap();
    fs::remove_file(&target).unwrap();
    h.run(&import, false);
    symlink("../../root.json", &target).unwrap();
    h.run(&import, false);
    fs::remove_file(&target).unwrap();
    fs::write(&target, "display.drf").unwrap();
    h.run(&import, true);
    for dir in ["techfile", "virtuoso", "sha256"] {
        let external = h.path(dir);
        let path = root.join(dir);
        fs::rename(&path, &external).unwrap();
        symlink(format!("../{dir}"), &path).unwrap();
        h.run(&import, false);
        fs::remove_file(&path).unwrap();
        fs::rename(&external, &path).unwrap();
    }
    let outside = h.path("analog.sha256");
    fs::rename(root.join(ANALOG), &outside).unwrap();
    symlink("../../analog.sha256", root.join(ANALOG)).unwrap();
    h.run(&import, false);
}

#[test]
fn placeopt_profile_binds_path_and_clears_host_overrides() {
    let h = Home::new();
    h.snapshot(1, false);
    let record = h.run(&["install"], true).pop().unwrap();
    assert!(record["trees"].get("ecc-sizer").is_none());
    assert!(h
        .cmd()
        .env("CHIPCOMPILER_ECC_PLACEOPT_ROOT", "leak")
        .env("ECC_PLACEOPT_BINARY", "leak")
        .env("CHIPCOMPILER_ECC_SIZER_ROOT", "leak")
        .args([
            "exec",
            "--",
            "sh",
            "-ec",
            r#"
            test -z "$ECC_PLACEOPT_BINARY$CHIPCOMPILER_ECC_SIZER_ROOT"
            test "$(command -v ecc-placeopt)" = "$CHIPCOMPILER_ECC_PLACEOPT_ROOT/bin/ecc-placeopt"
            ecc-placeopt --version
        "#
        ])
        .status()
        .unwrap()
        .success());
}

#[test]
fn backend_checks_all_selected_engines_and_requires_one() {
    for (placeopt, sizer, ok) in [
        (None, None, false),
        (Some(false), None, false),
        (Some(true), None, true),
        (Some(true), Some(true), true),
        (Some(false), Some(true), false),
        (Some(true), Some(false), false),
    ] {
        let h = Home::new();
        let mut snap = h.snapshot(1, false);
        let suite = snap["suites"]["backend_default"].as_array_mut().unwrap();
        suite.retain(|id| id != "ecc-placeopt");
        for (id, path, works) in [
            ("ecc-placeopt", "ecc-placeopt", placeopt),
            ("ecc-sizer", "bin/Sizer", sizer),
        ] {
            if let Some(works) = works {
                let script = if works {
                    "#!/bin/sh\ntest \"$*\" = --version\n"
                } else {
                    "#!/bin/sh\nexit 1\n"
                };
                snap["components"][id] = h.component(false, &[(path, script)]);
                snap["suites"]["backend_default"]
                    .as_array_mut()
                    .unwrap()
                    .push(json!(id));
            }
        }
        h.publish(2, &snap);
        let result = h.run(&["install"], ok).pop().unwrap();
        assert_eq!(h.path("state/active/cli.json").is_file(), ok);
        if !ok {
            assert_eq!(result["code"], "SELF_CHECK_FAILED");
            if placeopt.is_none() {
                assert!(result["message"]
                    .as_str()
                    .unwrap()
                    .contains("ecc-placeopt or legacy ecc-sizer"));
            }
        }
    }
}

#[test]
fn sizer_startup_checks_current_and_packaged_clis() {
    for args in [
        "--version",
        "-env /dev/null --help",
        "-env /dev/null -f /dev/null",
        "unavailable",
    ] {
        let h = Home::new();
        let mut snap = h.snapshot(1, false);
        let script = format!("#!/bin/sh\ntest \"$*\" = \"{args}\"\n");
        snap["components"]
            .as_object_mut()
            .unwrap()
            .remove("ecc-placeopt");
        for suite in ["backend_default", "studio_agent"] {
            snap["suites"][suite][2] = json!("ecc-sizer");
        }
        snap["components"]["ecc-sizer"] = h.component(false, &[("bin/Sizer", &script)]);
        h.publish(2, &snap);
        let ok = args != "unavailable";
        let result = h.run(&["install"], ok).pop().unwrap();
        assert_eq!(h.path("state/active/cli.json").is_file(), ok);
        if ok {
            assert!(result["env"]["CHIPCOMPILER_ECC_SIZER_ROOT"].is_string());
            assert!(result["env"]
                .get("CHIPCOMPILER_ECC_PLACEOPT_ROOT")
                .is_none());
        } else {
            assert_eq!(result["code"], "SELF_CHECK_FAILED");
        }
    }
}

#[test]
fn copy_mode_and_appimage_seed_survive_unmount() {
    let h = Home::new();
    let s = h.snapshot(1, false);
    let sha = s["components"]["ecc-placeopt"]["archive_sha256"]
        .as_str()
        .unwrap();
    fs::remove_file(h.path(&format!("data/objects/sha256/{sha}/archive.tar"))).unwrap();
    let seed = h.path(".mount_123/placeopt/bin/ecc-placeopt");
    fs::create_dir_all(seed.parent().unwrap()).unwrap();
    fs::write(&seed, "#!/bin/sh\nexit 0\n").unwrap();
    fs::set_permissions(&seed, fs::Permissions::from_mode(0o755)).unwrap();
    let source = format!("ecc-placeopt={}", h.path(".mount_123/placeopt").display());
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
fn upstream_9t_package_mapping_and_space_guard() {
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

    // Seven similarly named archives from a different PDK do not form a 9T profile.
    let packages = snap["components"].as_object_mut().unwrap();
    let io = packages
        .remove("pdk_pkg:ICsprout_55LLULP1225_IO_0901_gds")
        .unwrap();
    packages.insert("pdk_pkg:unrelated_IO_gds".into(), io);
    h.publish(4, &snap);
    assert!(h.run(&["resolve"], false)[0]["message"]
        .as_str()
        .unwrap()
        .contains("missing ics55-9t-standard"));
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
    let check = r#"
        test -z "$ECC_PDK_ROOT$CHIPCOMPILER_ECC_SIZER_ROOT"
        test -z "$CHIPCOMPILER_ECC_PLACEOPT_ROOT$ECC_PLACEOPT_BINARY"
        test "$ECOS_SNAPSHOT_DIGEST" = "$1"
    "#;
    assert!(h
        .cmd()
        .env("CHIPCOMPILER_ECC_PLACEOPT_ROOT", "leak")
        .env("ECC_PLACEOPT_BINARY", "leak")
        .env("ECC_PDK_ROOT", "leak")
        .env("CHIPCOMPILER_ECC_SIZER_ROOT", "leak")
        .args(["exec", "--snapshot", id, "--", "sh", "-ec", check, "sh", id])
        .status()
        .unwrap()
        .success());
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
    h.run(&["gc", "--keep-recent", "0"], true);
    let r = h.run(&["pdk", "status"], true).pop().unwrap();
    assert_eq!(r["binding"], id);
    assert!(h
        .cmd()
        .args(["exec", "--binding", &id, "--", "ecc", "version", "--json"])
        .output()
        .unwrap()
        .status
        .success());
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

fn age(path: &std::path::Path, seconds: u64) {
    fs::File::open(path)
        .unwrap()
        .set_modified(std::time::SystemTime::now() - std::time::Duration::from_secs(seconds))
        .unwrap();
}

#[test]
fn gc_protects_active_leased_and_recent_bindings_for_both_products() {
    let h = Home::new();
    let mut versions = vec![];
    let mut active = vec![];
    let mut profile_only = PathBuf::new();
    let leases = h.path("state/leases");
    for version in 1..=9 {
        let product = if [5, 7, 9].contains(&version) {
            "studio"
        } else {
            "cli"
        };
        let snap = h.snapshot(version, false);
        let r = h
            .run(&["install", "--profile", product], true)
            .pop()
            .unwrap();
        let pointer = h.path(&format!("state/active/{product}.json"));
        let ptr: serde_json::Value = serde_json::from_slice(&fs::read(&pointer).unwrap()).unwrap();
        let binding = h
            .path("state/bindings")
            .join(format!("{}.json", ptr["binding"].as_str().unwrap()));
        let profile = h
            .path("state/profiles")
            .join(format!("{}.json", r["profile"].as_str().unwrap()));
        age(&binding, 100 - version);
        age(&profile, 100 - version);
        match version {
            1..=3 => {
                let lease = leases.join(format!("{version}.json"));
                let pid = if version == 2 {
                    std::process::id()
                } else {
                    i32::MAX as u32
                };
                save(
                    &lease,
                    &json!({"pid":pid, "binding":r, "snapshot_digest": r["snapshot_digest"]}),
                );
                if version != 3 {
                    age(&lease, 7200);
                }
            }
            4 | 5 => active.push((pointer, ptr)),
            7 => profile_only = binding, // only the profile copy remains
            _ => {}
        }
        let base = &snap["components"]["pdk_pkg:icsprout55-base"];
        versions.push([
            h.path("data/trees")
                .join(base["tree_sha256"].as_str().unwrap()),
            PathBuf::from(r["pdk_root"].as_str().unwrap()),
            h.path("data/objects/sha256")
                .join(base["archive_sha256"].as_str().unwrap()),
        ]);
    }
    // Current pointers can select older versions than the newest bindings.
    for (path, ptr) in active {
        save(&path, &ptr);
    }
    fs::remove_file(profile_only).unwrap();
    let downloads = h.path("cache/downloads");
    for name in ["old.part", "old.part.json", "fresh.part", "other.bad"] {
        let path = downloads.join(name);
        fs::write(&path, b"partial").unwrap();
        if name != "fresh.part" {
            age(&path, 7200);
        }
    }
    let preview = h.run(&["gc", "--dry-run"], true).pop().unwrap();
    assert_eq!(preview["event"], "complete");
    assert_eq!(preview["ok"], true);
    assert_eq!(preview["dry_run"], true);
    assert_eq!(preview["kept_bindings"], 8);
    assert_eq!(preview["removed_trees"], 1);
    assert_eq!(preview["removed_views"], 1);
    assert_eq!(preview["removed_partials"], 2);
    assert!(preview["removed_objects"].as_u64().unwrap() > 0);
    assert!(preview["reclaimed_bytes"].as_u64().unwrap() > 0);
    assert!(versions.iter().flatten().all(|p| p.is_dir()));
    assert_eq!(versions[0][0].metadata().unwrap().mode() & 0o777, 0o555);
    assert!(leases.join("1.json").exists());
    assert!(downloads.join("old.part").exists());

    let actual = h.run(&["gc"], true).pop().unwrap();
    assert_eq!(actual["dry_run"], false);
    for field in [
        "removed_trees",
        "removed_views",
        "removed_objects",
        "removed_partials",
        "reclaimed_bytes",
        "kept_bindings",
    ] {
        assert_eq!(preview[field], actual[field], "{field}");
    }
    for (index, paths) in versions.iter().enumerate() {
        for path in paths {
            assert_eq!(path.is_dir(), index != 0, "{path:?}");
        }
    }
    assert!(!leases.join("1.json").exists());
    assert!(leases.join("2.json").exists());
    assert!(leases.join("3.json").exists());
    assert!(!downloads.join("old.part").exists());
    assert!(!downloads.join("old.part.json").exists());
    assert!(downloads.join("fresh.part").exists());
    assert!(downloads.join("other.bad").exists());
    assert_eq!(h.run(&["gc"], true)[0]["reclaimed_bytes"], 0);

    let no_history = h.run(&["gc", "--keep-recent", "0"], true).pop().unwrap();
    assert_eq!(no_history["kept_bindings"], 4);
    for (index, paths) in versions.iter().enumerate() {
        for path in paths {
            assert_eq!(path.exists(), (1..=4).contains(&index), "{path:?}");
        }
    }
    assert_eq!(fs::read_dir(h.path("data/snapshots")).unwrap().count(), 9);
}

#[test]
fn gc_does_not_follow_external_links_or_chmod_shared_files() {
    let h = Home::new();
    h.snapshot(1, false);
    let external = h.path("shared-pdk");
    fs::create_dir_all(external.join("IP")).unwrap();
    fs::write(external.join("VERSION"), "ics55-v2").unwrap();
    let lib = external.join("IP/a.lib");
    fs::write(&lib, "a").unwrap();
    fs::write(
        external.join("release-files.sha256"),
        format!("{}  IP/a.lib\n", hash("a")),
    )
    .unwrap();
    h.run(
        &["install", "--shared-pdk", external.to_str().unwrap()],
        true,
    );
    let orphan = h.path("data/trees").join(hash("unused"));
    fs::create_dir_all(orphan.join("child")).unwrap();
    fs::hard_link(&lib, orphan.join("child/hardlink")).unwrap();
    symlink(&external, orphan.join("child/link")).unwrap();
    symlink(&external, h.path("data/views/pdk").join(hash("external"))).unwrap();
    fs::set_permissions(orphan.join("child"), fs::Permissions::from_mode(0o555)).unwrap();
    fs::set_permissions(&lib, fs::Permissions::from_mode(0o444)).unwrap();
    fs::set_permissions(&external, fs::Permissions::from_mode(0o555)).unwrap();

    let unreadable = h.path("state/leases/unknown.json");
    fs::write(&unreadable, b"{").unwrap();
    age(&unreadable, 7200);
    assert_eq!(h.run(&["gc"], true)[0]["skipped"], "unreadable lease");
    assert!(orphan.is_dir() && unreadable.is_file());
    fs::remove_file(unreadable).unwrap();
    assert_eq!(h.run(&["gc"], true)[0]["removed_trees"], 1);
    assert!(!orphan.exists());
    assert_eq!(fs::read(&lib).unwrap(), b"a");
    assert_eq!(lib.metadata().unwrap().mode() & 0o777, 0o444);
    assert_eq!(external.metadata().unwrap().mode() & 0o777, 0o555);

    fs::rename(h.path("data/trees"), h.path("saved")).unwrap();
    symlink(&external, h.path("data/trees")).unwrap();
    let error = h.run(&["gc"], false);
    assert!(error[0]["message"]
        .as_str()
        .unwrap()
        .contains("redirected GC directory"));
    assert!(lib.exists());
}

#[test]
fn gc_honors_download_leases_and_fails_closed_on_damaged_snapshot() {
    let h = Home::new();
    let snap = h.snapshot(1, false);
    let r = h.run(&["install"], true).pop().unwrap();
    let id = r["snapshot_digest"].as_str().unwrap();
    let lease = h.path("state/leases/install.json");
    let view = PathBuf::from(r["pdk_root"].as_str().unwrap());
    save(
        &lease,
        &json!({"pid":std::process::id(),"snapshot_digest":id,"trees":r["trees"],"view_sha256":view.file_name().unwrap().to_str().unwrap()}),
    );
    fs::remove_file(h.path("state/active/cli.json")).unwrap();
    let args = ["gc", "--keep-recent", "0"];
    let result = h.run(&args, true);
    assert_eq!(result[0]["removed_trees"], 0);
    assert_eq!(result[0]["removed_views"], 0);
    for key in r["trees"].as_object().unwrap().keys() {
        assert!(h
            .path("data/objects/sha256")
            .join(snap["components"][key]["archive_sha256"].as_str().unwrap())
            .is_dir());
    }
    let orphan = h.path("data/trees").join(hash("orphan"));
    fs::create_dir(&orphan).unwrap();
    save(
        &h.path(&format!("data/snapshots/{id}.json")),
        &json!({"payload":{}}),
    );
    h.run(&args, false);
    assert!(orphan.exists());
}

#[test]
fn gc_can_run_while_exec_pins_a_superseded_profile() {
    use std::{
        io::{BufRead, BufReader},
        process::Stdio,
    };
    let h = Home::new();
    h.snapshot(1, false);
    let old = h.run(&["install"], true).pop().unwrap();
    let view = PathBuf::from(old["pdk_root"].as_str().unwrap());
    let mut job = h
        .cmd()
        .args([
            "exec",
            "--",
            "sh",
            "-c",
            r#"echo ready; read -r line; test -f "$ECC_PDK_ROOT/IP/a.lib""#,
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let mut ready = String::new();
    BufReader::new(job.stdout.take().unwrap())
        .read_line(&mut ready)
        .unwrap();
    assert_eq!(ready, "ready\n");
    h.snapshot(2, false);
    h.run(&["install"], true);
    let args = ["gc", "--keep-recent", "0"];
    assert_eq!(h.run(&args, true)[0]["removed_views"], 0);
    assert!(view.exists());
    drop(job.stdin.take());
    assert!(job.wait().unwrap().success());
    assert_eq!(h.run(&args, true)[0]["removed_views"], 1);
    assert!(!view.exists());
}

#[test]
fn gc_counts_only_the_last_link_when_removing_multiple_views() {
    let h = Home::new();
    let original = h.path("data/trees").join(hash("unused")).join("file");
    fs::create_dir_all(original.parent().unwrap()).unwrap();
    fs::write(&original, b"one copy").unwrap();
    for number in ["a", "b", "c"] {
        let dir = h.path("data/views/pdk").join(hash(number));
        fs::create_dir_all(&dir).unwrap();
        fs::hard_link(&original, dir.join("file")).unwrap();
    }
    assert_eq!(h.run(&["gc", "--dry-run"], true)[0]["reclaimed_bytes"], 8);
    assert_eq!(h.run(&["gc"], true)[0]["reclaimed_bytes"], 8);
}

#[test]
fn exec_binding_selects_exact_studio_trees_and_lease_for_shared_snapshot() {
    let h = Home::new();
    h.snapshot(1, false);
    let cli = h
        .run(&["install", "--pdk-profile", "lite"], true)
        .pop()
        .unwrap();
    let studio = h
        .run(
            &[
                "install",
                "--profile",
                "studio",
                "--pdk-profile",
                "full",
                "--with-agent",
            ],
            true,
        )
        .pop()
        .unwrap();
    assert_eq!(cli["snapshot_digest"], studio["snapshot_digest"]);
    assert_ne!(cli["binding"], studio["binding"]);
    let id = studio["binding"].as_str().unwrap();
    let path = h.path(&format!("state/bindings/{id}.json"));
    let bytes = fs::read(&path).unwrap();
    assert_eq!(id, hash(&bytes));
    let binding: serde_json::Value = serde_json::from_slice(&bytes).unwrap();
    assert!(binding.get("binding").is_none());
    let out = h
        .cmd()
        .args([
            "exec",
            "--binding",
            id,
            "--",
            "sh",
            "-ec",
            r#"test -f "$ECC_PDK_ROOT/IP/c.lib"
           test "$(command -v ecos-agent)" = "$ECOS_AGENT_BIN"
           echo "$ECOS_PROFILE"
           echo "$ECC_PDK_ROOT"
           echo "$ECOS_AGENT_BIN"
           cat "$ECOS_HOME"/state/leases/*.json"#,
        ])
        .output()
        .unwrap();
    assert!(out.status.success(), "{out:?}");
    let stdout = String::from_utf8(out.stdout).unwrap();
    let mut lines = stdout.lines();
    assert_eq!(lines.next(), studio["profile"].as_str());
    assert_eq!(lines.next(), studio["pdk_root"].as_str());
    assert_eq!(lines.next(), studio["env"]["ECOS_AGENT_BIN"].as_str());
    let lease: serde_json::Value = serde_json::from_str(lines.next().unwrap()).unwrap();
    assert_eq!(lease["binding"], binding);
    for (option, value) in [
        ("--profile", "cli"),
        ("--snapshot", studio["snapshot_digest"].as_str().unwrap()),
    ] {
        h.run(
            &["exec", "--binding", id, option, value, "--", "true"],
            false,
        );
    }
    h.run(&["exec", "--binding", "../bad", "--", "true"], false);
    fs::write(path, [bytes.as_slice(), b" "].concat()).unwrap();
    let failed = h.run(&["exec", "--binding", id, "--", "true"], false);
    assert!(failed[0]["message"]
        .as_str()
        .unwrap()
        .contains("corrupt binding"));
}

#[test]
fn offline_failures_report_observed_pointers_throughout_the_lifecycle() {
    let h = Home::new();
    assert_eq!(
        h.run(&["resolve"], false)[0]["previous_active_state"],
        "absent"
    );
    h.snapshot(1, false);
    h.run(&["install", "--pdk-profile", "lite"], true);
    let active = h.path("state/active/cli.json");
    let before = fs::read(&active).unwrap();
    fs::remove_file(h.path("cache/metadata/channels-stable.json")).unwrap();
    fs::remove_dir_all(h.path("data/objects")).unwrap();
    for args in [
        &["resolve"][..],
        &["fetch"],
        &["install"],
        &["pdk", "add", "full"],
        &["pdk", "import", h.path("missing").to_str().unwrap()],
    ] {
        let events = h.run(args, false);
        let error = events.last().unwrap();
        assert_eq!(error["previous_active_state"], "preserved", "{args:?}");
        assert_eq!(error["previous_active_preserved"], true);
        assert_eq!(before, fs::read(&active).unwrap());
    }

    fs::remove_dir_all(h.path("data/snapshots")).unwrap();
    let error = h
        .run(&["doctor", "--verify-integrity"], false)
        .pop()
        .unwrap();
    assert_eq!(error["previous_active_state"], "preserved");
    assert_eq!(error["previous_active_preserved"], true);
    fs::write(active, b"{").unwrap();
    for op in ["resolve", "install", "doctor"] {
        assert_eq!(h.run(&[op], false)[0]["previous_active_state"], "unknown");
    }
}

#[test]
fn ecc_only_rejects_pdk_add_until_toolchain_installed() {
    let h = Home::new();
    h.snapshot(1, false);
    h.run(&["install", "--ecc-only"], true);
    let error = h.run(&["pdk", "add", "lite"], false).pop().unwrap();
    assert!(error["message"]
        .as_str()
        .unwrap()
        .contains("--with-toolchain"));
    assert_eq!(error["previous_active_state"], "preserved");
    h.run(&["install", "--with-toolchain"], true);
    h.run(&["pdk", "add", "full"], true);
}

#[test]
fn gc_prunes_stale_records_and_scratch_without_breaking_doctor() {
    let h = Home::new();
    h.snapshot(1, false);
    h.run(&["install", "--pdk-profile", "lite"], true);
    let mut old_paths = vec![];
    for version in 1..=4 {
        if version > 1 {
            h.snapshot(version, false);
        }
        let result = h
            .run(&["install", "--profile", "studio"], true)
            .pop()
            .unwrap();
        for (dir, field) in [
            ("profiles", "profile"),
            ("bindings", "binding"),
            ("installations", "snapshot_digest"),
        ] {
            let path = h.path(&format!(
                "state/{dir}/{}.json",
                result[field].as_str().unwrap()
            ));
            age(&path, 100 - version);
            // Version 1 shares the snapshot with CLI. Its installation index is protected.
            if version <= 2 && !(version == 1 && dir == "installations") {
                old_paths.push(path);
            }
        }
    }
    for dir in ["data/quarantine", "data/.staging"] {
        let root = h.path(dir);
        fs::create_dir_all(root.join("old")).unwrap();
        fs::write(root.join("old/file"), b"broken").unwrap();
        fs::write(root.join("old-file"), b"incomplete").unwrap();
        fs::write(root.join("new-file"), b"recent").unwrap();
        for name in ["old", "old-file"] {
            let path = root.join(name);
            age(&path, 7200);
            old_paths.push(path);
        }
    }
    let registry = h.path("state/installations/registry.json");
    let before = fs::read(&registry).unwrap();
    let unknown = h.path("state/leases/unreadable.json");
    fs::write(&unknown, b"{").unwrap();
    assert_eq!(h.run(&["gc"], true)[0]["removed_bindings"], 0);
    fs::remove_file(unknown).unwrap();
    let preview = h.run(&["gc", "--dry-run"], true).pop().unwrap();
    assert_eq!(preview["removed_bindings"], 2);
    assert!(old_paths.iter().all(|p| p.exists()));
    let result = h.run(&["gc"], true).pop().unwrap();
    assert_eq!(result["removed_bindings"], 2);
    assert_eq!(result["reclaimed_bytes"], preview["reclaimed_bytes"]);
    for path in old_paths {
        assert!(!path.exists(), "{path:?}");
    }
    assert_eq!(before, fs::read(registry).unwrap());
    for dir in ["data/quarantine", "data/.staging"] {
        assert!(h.path(dir).join("new-file").exists());
    }
    let report = h
        .run(&["doctor", "--verify-integrity"], true)
        .pop()
        .unwrap();
    assert_eq!(report["profiles_checked"], 3);
    assert_eq!(h.run(&["gc"], true)[0]["removed_bindings"], 0);
}

fn remove_cached_pdk_archives(h: &Home, snap: &serde_json::Value) {
    for (id, comp) in snap["components"].as_object().unwrap() {
        if id.starts_with("pdk_pkg:") {
            let sha = comp["archive_sha256"].as_str().unwrap();
            let dir = h.path(&format!("data/objects/sha256/{sha}"));
            if dir.exists() {
                fs::remove_dir_all(dir).unwrap();
            }
        }
    }
}

fn create_external_pdk_at(h: &Home, name: &str) -> PathBuf {
    let root = h.path(name);
    fs::create_dir_all(root.join("IP/IO/liberty")).unwrap();
    fs::create_dir_all(root.join("model/spectre")).unwrap();
    fs::create_dir_all(root.join("sha256")).unwrap();
    fs::write(root.join("VERSION"), "ics55-v2\n").unwrap();
    fs::write(root.join("IP/a.lib"), "a").unwrap();
    fs::write(root.join("IP/IO/liberty/io.lib"), "io").unwrap();
    fs::write(root.join("model/spectre/model.lib"), "model").unwrap();
    fs::write(
        root.join("sha256/release-files.sha256"),
        format!(
            "{}  IP/a.lib\n{}  IP/IO/liberty/io.lib\n{}  model/spectre/model.lib\n",
            hash("a"),
            hash("io"),
            hash("model")
        ),
    )
    .unwrap();
    root
}

#[test]
fn pdk_import_before_install_reuses_external_pdk() {
    let h = Home::new();
    let snap = h.snapshot(1, false);
    remove_cached_pdk_archives(&h, &snap);

    // Without an external PDK, managed resolve must report missing PDK archives to download.
    let managed_plan = h.run(&["resolve", "--managed-pdk"], true).pop().unwrap();
    assert_eq!(managed_plan["pdk_source"], "managed");
    assert_eq!(managed_plan["pdk_ownership"], "managed");
    assert!(managed_plan["pdk_root"].is_null());
    assert!(managed_plan["download_bytes"].as_u64().unwrap() > 0);
    assert!(managed_plan["components"]
        .as_array()
        .unwrap()
        .iter()
        .any(|c| c["id"].as_str().unwrap().starts_with("pdk_pkg:")));

    let root = create_external_pdk_at(&h, "imported-pdk");
    let path = root.canonicalize().unwrap();
    let path_str = path.to_str().unwrap();

    // Import twice to confirm metadata and deduplication in registry.json.
    let imported = h.run(&["pdk", "import", path_str], true).pop().unwrap();
    assert_eq!(imported["kind"], "pdk_import");
    assert_eq!(imported["ownership"], "imported");
    assert_eq!(imported["pdk_root"], path_str);
    assert!(imported["updated_at"].is_string());
    h.run(&["pdk", "import", path_str], true);
    let reg: serde_json::Value =
        serde_json::from_slice(&fs::read(h.path("state/installations/registry.json")).unwrap())
            .unwrap();
    assert_eq!(reg["entries"].as_object().unwrap().len(), 1);

    // Fresh install WITHOUT --shared-pdk must reuse the imported PDK cleanly offline.
    let events = h.run(&["install"], true);
    let plan = &events[0];
    assert_eq!(plan["event"], "plan");
    assert_eq!(plan["download_bytes"], 0);
    assert_eq!(plan["pdk_ownership"], "imported");
    assert_eq!(plan["pdk_root"], path_str);
    assert_eq!(plan["pdk_source"], "registry");
    assert!(plan["required_disk_bytes"].as_u64().unwrap() < 6 << 30);
    assert!(plan["components"]
        .as_array()
        .unwrap()
        .iter()
        .all(|c| !c["id"].as_str().unwrap().starts_with("pdk_pkg:")));

    let complete = events.last().unwrap();
    assert_eq!(complete["event"], "complete");
    assert_eq!(complete["pdk_root"], path_str);
    assert_eq!(complete["ownership"], "imported");
    assert!(complete["trees"]
        .as_object()
        .unwrap()
        .keys()
        .all(|id| !id.starts_with("pdk_pkg:")));

    // Legacy registry entry without kind/updated_at is still reused, and a broken newer import warns.
    let h2 = Home::new();
    let snap2 = h2.snapshot(1, false);
    remove_cached_pdk_archives(&h2, &snap2);
    let legacy_dir = create_external_pdk_at(&h2, "legacy-import")
        .canonicalize()
        .unwrap();
    let broken_dir = create_external_pdk_at(&h2, "broken-import")
        .canonicalize()
        .unwrap();
    save(
        &h2.path("state/installations/registry.json"),
        &json!({
            "schema_version": 1,
            "entries": {
                "legacy": {
                    "ok": true,
                    "pdk_root": legacy_dir.to_str().unwrap(),
                    "ownership": "imported"
                }
            }
        }),
    );
    h2.run(&["pdk", "import", broken_dir.to_str().unwrap()], true);
    fs::remove_dir_all(&broken_dir).unwrap();
    let (events2, stderr2) = h2.run_with_env(&["install"], &[], true);
    let plan2 = &events2[0];
    assert_eq!(plan2["pdk_source"], "registry");
    assert_eq!(plan2["pdk_ownership"], "imported");
    assert_eq!(plan2["pdk_root"], legacy_dir.to_str().unwrap());
    assert!(plan2["pdk_warnings"]
        .as_array()
        .unwrap()
        .iter()
        .any(|w| w.as_str().unwrap().contains("broken-import")));
    assert!(stderr2.contains("broken-import"));
}

#[test]
fn env_pdk_root_auto_reused_and_managed_pdk_overrides() {
    // 1. Valid ECC_PDK_ROOT is auto-reused without needing PDK archives.
    let h = Home::new();
    let snap = h.snapshot(1, false);
    remove_cached_pdk_archives(&h, &snap);
    let root = create_external_pdk_at(&h, "env-pdk")
        .canonicalize()
        .unwrap();
    let root_str = root.to_str().unwrap();

    let (events, _) = h.run_with_env(&["install"], &[("ECC_PDK_ROOT", root_str)], true);
    let plan = &events[0];
    assert_eq!(plan["pdk_source"], "env");
    assert_eq!(plan["pdk_ownership"], "shared-readonly");
    assert_eq!(plan["pdk_root"], root_str);
    assert_eq!(plan["download_bytes"], 0);
    assert!(plan["required_disk_bytes"].as_u64().unwrap() < 6 << 30);
    assert!(plan["components"]
        .as_array()
        .unwrap()
        .iter()
        .all(|c| !c["id"].as_str().unwrap().starts_with("pdk_pkg:")));
    let complete = events.last().unwrap();
    assert_eq!(complete["pdk_root"], root_str);
    assert_eq!(complete["ownership"], "shared-readonly");
    assert!(complete["trees"]
        .as_object()
        .unwrap()
        .keys()
        .all(|id| !id.starts_with("pdk_pkg:")));

    // 2. Invalid ECC_PDK_ROOT warns and falls through to valid CHIPCOMPILER_ICS55_PDK_ROOT.
    let h_fallback = Home::new();
    let snap_fb = h_fallback.snapshot(1, false);
    remove_cached_pdk_archives(&h_fallback, &snap_fb);
    let valid_secondary = create_external_pdk_at(&h_fallback, "secondary-pdk")
        .canonicalize()
        .unwrap();
    let bad_primary = h_fallback.path("missing-pdk");
    let (events_fb, stderr_fb) = h_fallback.run_with_env(
        &["install"],
        &[
            ("ECC_PDK_ROOT", bad_primary.to_str().unwrap()),
            (
                "CHIPCOMPILER_ICS55_PDK_ROOT",
                valid_secondary.to_str().unwrap(),
            ),
        ],
        true,
    );
    assert_eq!(events_fb[0]["pdk_source"], "env");
    assert_eq!(events_fb[0]["pdk_root"], valid_secondary.to_str().unwrap());
    assert!(stderr_fb.contains("ECC_PDK_ROOT"));

    // 3. --managed-pdk overrides ECC_PDK_ROOT and installs managed PDK.
    let h_managed = Home::new();
    h_managed.snapshot(1, false);
    let root_m = create_external_pdk_at(&h_managed, "env-pdk")
        .canonicalize()
        .unwrap();
    let (events_m, _) = h_managed.run_with_env(
        &["install", "--managed-pdk"],
        &[("ECC_PDK_ROOT", root_m.to_str().unwrap())],
        true,
    );
    assert_eq!(events_m[0]["pdk_source"], "managed");
    assert_eq!(events_m[0]["pdk_ownership"], "managed");
    assert!(events_m[0]["pdk_root"].is_null());
    assert_eq!(events_m.last().unwrap()["ownership"], "managed");
    assert!(events_m.last().unwrap()["trees"]
        .as_object()
        .unwrap()
        .keys()
        .any(|id| id.starts_with("pdk_pkg:")));

    // 4. ECOSUP_IGNORE_ENV_PDK=1 disables env auto-discovery and installs managed PDK.
    let h_ignore = Home::new();
    h_ignore.snapshot(1, false);
    let root_i = create_external_pdk_at(&h_ignore, "env-pdk")
        .canonicalize()
        .unwrap();
    let (events_i, _) = h_ignore.run_with_env(
        &["install"],
        &[
            ("ECC_PDK_ROOT", root_i.to_str().unwrap()),
            ("ECOSUP_IGNORE_ENV_PDK", "1"),
        ],
        true,
    );
    assert_eq!(events_i[0]["pdk_source"], "managed");
    assert_eq!(events_i[0]["pdk_ownership"], "managed");
    assert!(events_i[0]["pdk_root"].is_null());

    // 5. Corrupted/legacy ECC_PDK_ROOT never crashes; warns and falls back to managed standard.
    let h_bad = Home::new();
    h_bad.snapshot(1, false);
    let legacy_pdk = h_bad.path("old-pdk");
    fs::create_dir_all(&legacy_pdk).unwrap();
    fs::write(legacy_pdk.join("VERSION"), "ics55-v1\n").unwrap();
    let (events_b, stderr_b) = h_bad.run_with_env(
        &["install"],
        &[("ECC_PDK_ROOT", legacy_pdk.to_str().unwrap())],
        true,
    );
    assert_eq!(events_b[0]["pdk_source"], "managed");
    assert_eq!(events_b[0]["pdk_ownership"], "managed");
    assert_eq!(events_b[0]["pdk_profile"], "ics55-9t-standard");
    assert!(events_b[0]["pdk_warnings"]
        .as_array()
        .unwrap()
        .iter()
        .any(|w| w.as_str().unwrap().contains("ECC_PDK_ROOT")));
    assert!(stderr_b.contains("ECC_PDK_ROOT") && stderr_b.contains("ics55-v2"));
    assert_eq!(events_b.last().unwrap()["ownership"], "managed");
}

#[test]
fn shared_pdk_does_not_require_6gib_cold_floor() {
    let h = Home::new();
    h.snapshot(1, false);
    let root = create_external_pdk_at(&h, "shared-pdk")
        .canonicalize()
        .unwrap();
    let path = root.to_str().unwrap();

    let managed = h.run(&["resolve", "--managed-pdk"], true).pop().unwrap();
    assert!(managed["required_disk_bytes"].as_u64().unwrap() >= 6 << 30);
    assert_eq!(managed["pdk_source"], "managed");
    assert_eq!(managed["pdk_ownership"], "managed");
    assert!(managed["pdk_root"].is_null());

    let shared = h
        .run(&["resolve", "--shared-pdk", path], true)
        .pop()
        .unwrap();
    assert!(shared["required_disk_bytes"].as_u64().unwrap() < 6 << 30);
    assert_eq!(shared["pdk_ownership"], "shared-readonly");
    assert_eq!(shared["pdk_root"], path);
    assert_eq!(shared["pdk_source"], "flag");
    assert!(shared["components"]
        .as_array()
        .unwrap()
        .iter()
        .all(|c| !c["id"].as_str().unwrap().starts_with("pdk_pkg:")));

    let ecc_only = h.run(&["resolve", "--ecc-only"], true).pop().unwrap();
    assert!(ecc_only["required_disk_bytes"].as_u64().unwrap() < 6 << 30);
    assert!(ecc_only["pdk_ownership"].is_null());
    assert!(ecc_only["pdk_root"].is_null());
    assert_eq!(ecc_only["pdk_source"], "none");

    // Explicit --shared-pdk must fail closed and never silently fall back to managed download.
    let bad = h.path("bad-shared");
    fs::create_dir_all(&bad).unwrap();
    let err = h
        .run(&["install", "--shared-pdk", bad.to_str().unwrap()], false)
        .pop()
        .unwrap();
    assert!(err["message"].as_str().unwrap().contains("--managed-pdk"));
    assert!(!h.path("state/active/cli.json").exists());
}

#[test]
fn upgrade_with_pdk_profile_protects_external_pdk_without_managed_flag() {
    let h = Home::new();
    h.snapshot(1, false);
    let root = create_external_pdk_at(&h, "shared-pdk")
        .canonicalize()
        .unwrap();
    let path = root.to_str().unwrap();

    h.run(&["install", "--shared-pdk", path], true);
    let active = h.path("state/active/cli.json");
    h.snapshot(2, false);

    // Plain upgrade without --pdk-profile preserves the external PDK binding.
    let upgraded = h.run(&["install"], true);
    assert_eq!(upgraded[0]["pdk_source"], "active");
    assert_eq!(upgraded[0]["pdk_ownership"], "shared-readonly");
    assert_eq!(upgraded[0]["pdk_root"], path);
    assert!(upgraded[0]["required_disk_bytes"].as_u64().unwrap() < 6 << 30);
    assert_eq!(upgraded.last().unwrap()["pdk_root"], path);
    assert_eq!(upgraded.last().unwrap()["ownership"], "shared-readonly");

    let before = fs::read(&active).unwrap();

    // Passing --pdk-profile standard WITHOUT --managed-pdk must be blocked to prevent surprise downloads.
    let blocked = h
        .run(&["install", "--pdk-profile", "standard"], false)
        .pop()
        .unwrap();
    let msg = blocked["message"].as_str().unwrap();
    assert!(msg.contains(path), "{msg}");
    assert!(msg.contains("--managed-pdk"), "{msg}");
    assert_eq!(blocked["previous_active_preserved"], true);
    assert_eq!(blocked["previous_active_state"], "preserved");
    assert_eq!(fs::read(&active).unwrap(), before);

    // Passing --pdk-profile standard WITH --managed-pdk switches cleanly to managed PDK.
    let switched = h.run(
        &["install", "--pdk-profile", "standard", "--managed-pdk"],
        true,
    );
    assert_eq!(switched[0]["pdk_source"], "managed");
    assert_eq!(switched[0]["pdk_ownership"], "managed");
    assert!(switched[0]["pdk_root"].is_null());
    let complete = switched.last().unwrap();
    assert_eq!(complete["ownership"], "managed");
    assert_eq!(complete["pdk_profile"], "ics55-9t-standard");
    assert!(complete["trees"]
        .as_object()
        .unwrap()
        .keys()
        .any(|id| id.starts_with("pdk_pkg:")));

    // CLI conflicts: --managed-pdk cannot combine with --shared-pdk or --ecc-only.
    h.run(&["resolve", "--managed-pdk", "--shared-pdk", path], false);
    h.run(&["resolve", "--managed-pdk", "--ecc-only"], false);
}

#[test]
fn external_pdk_with_git_dir_verifies_cleanly() {
    let h = Home::new();
    h.snapshot(1, false);
    let root = create_external_pdk_at(&h, "git-pdk");
    let git_dir = root.join(".git");
    fs::create_dir_all(git_dir.join("objects/pack")).unwrap();
    fs::create_dir_all(git_dir.join("hooks")).unwrap();
    fs::write(git_dir.join("HEAD"), "ref: refs/heads/main\n").unwrap();
    fs::write(git_dir.join("objects/pack/test.pack"), "packdata").unwrap();
    fs::write(git_dir.join("scratch.lib"), "not-a-pdk-file").unwrap();
    symlink("/nonexistent/git/hook", git_dir.join("hooks/post-checkout")).unwrap();

    let path = root.canonicalize().unwrap();
    let path_str = path.to_str().unwrap();

    h.run(&["pdk", "import", path_str], true);
    h.run(&["install", "--shared-pdk", path_str], true);
    h.run(&["doctor", "--verify-integrity"], true);

    // Top-level .git worktree pointer file is also skipped cleanly.
    fs::remove_dir_all(&git_dir).unwrap();
    fs::write(&git_dir, "gitdir: /tmp/worktree/.git/worktrees/pdk\n").unwrap();
    h.run(&["pdk", "import", path_str], true);
    h.run(&["doctor", "--verify-integrity"], true);

    // Top-level .git symlink and nested .git symlinks must still be rejected.
    fs::remove_file(&git_dir).unwrap();
    symlink("/tmp/some-git-dir", &git_dir).unwrap();
    let sym_err = h.run(&["pdk", "import", path_str], false).pop().unwrap();
    assert!(sym_err["message"]
        .as_str()
        .unwrap()
        .contains("unsupported external PDK entry .git"));
    fs::remove_file(&git_dir).unwrap();

    fs::create_dir_all(root.join("IP/.git")).unwrap();
    symlink("/tmp/bad", root.join("IP/.git/link")).unwrap();
    let nested_err = h.run(&["pdk", "import", path_str], false).pop().unwrap();
    assert!(nested_err["message"]
        .as_str()
        .unwrap()
        .contains("IP/.git/link"));
    fs::remove_dir_all(root.join("IP/.git")).unwrap();

    // Restore valid .git dir, then tamper a real PDK payload: must still report SHA_MISMATCH.
    fs::create_dir_all(&git_dir).unwrap();
    fs::write(git_dir.join("HEAD"), "ref: refs/heads/main\n").unwrap();
    fs::write(root.join("IP/a.lib"), "tampered").unwrap();
    for args in [
        &["pdk", "import", path_str][..],
        &["install", "--shared-pdk", path_str],
        &["doctor", "--verify-integrity"],
    ] {
        let err = h.run(args, false).pop().unwrap();
        assert_eq!(err["code"], "SHA_MISMATCH", "{args:?}: {err}");
        assert!(err["message"].as_str().unwrap().contains("IP/a.lib"));
    }
}

#[test]
fn sibling_external_pdk_managed_guard_and_corrupt_registry_handling() {
    let h = Home::new();
    let snap = h.snapshot(1, false);
    remove_cached_pdk_archives(&h, &snap);
    let root = create_external_pdk_at(&h, "cli-shared")
        .canonicalize()
        .unwrap();
    let path = root.to_str().unwrap();

    // CLI binds external PDK with lite tier; Studio fresh install reuses it even with ECOSUP_IGNORE_ENV_PDK=1.
    h.run(
        &["install", "--shared-pdk", path, "--pdk-profile", "lite"],
        true,
    );
    let (studio_events, _) = h.run_with_env(
        &["install", "--profile", "studio"],
        &[("ECOSUP_IGNORE_ENV_PDK", "1")],
        true,
    );
    assert_eq!(studio_events[0]["pdk_source"], "registry");
    assert_eq!(studio_events[0]["pdk_ownership"], "shared-readonly");
    assert_eq!(studio_events[0]["pdk_root"], path);
    assert_eq!(studio_events[0]["pdk_profile"], "ics55-9t-lite");
    assert_eq!(studio_events.last().unwrap()["pdk_root"], path);

    // Managed PDK view cannot be bound as external via pdk import, --shared-pdk, or env.
    let h_managed = Home::new();
    h_managed.snapshot(1, false);
    let managed = h_managed
        .run(&["install", "--managed-pdk"], true)
        .pop()
        .unwrap();
    let view_path = managed["pdk_root"].as_str().unwrap();
    let import_view = h_managed
        .run(&["pdk", "import", view_path], false)
        .pop()
        .unwrap();
    assert!(import_view["message"]
        .as_str()
        .unwrap()
        .contains("managed ecosup storage path"));
    let shared_view = h_managed
        .run(&["install", "--shared-pdk", view_path], false)
        .pop()
        .unwrap();
    assert!(shared_view["message"]
        .as_str()
        .unwrap()
        .contains("managed ecosup storage path"));

    let h_env_view = Home::new();
    h_env_view.snapshot(1, false);
    let (env_view_events, env_view_stderr) =
        h_env_view.run_with_env(&["install"], &[("ECC_PDK_ROOT", view_path)], true);
    assert_eq!(env_view_events[0]["pdk_source"], "managed");
    assert!(env_view_stderr.contains("managed ecosup storage path"));

    // --managed-pdk expands an --ecc-only profile and pdk add reports managed pdk_source.
    let h_expand = Home::new();
    h_expand.snapshot(1, false);
    h_expand.run(&["install", "--ecc-only"], true);
    let expanded = h_expand.run(&["install", "--managed-pdk"], true);
    assert_eq!(expanded[0]["pdk_source"], "managed");
    assert_eq!(expanded.last().unwrap()["ecc_only"], false);
    let added = h_expand.run(&["pdk", "add", "full"], true);
    assert_eq!(added[0]["pdk_source"], "managed");
    assert_eq!(added[0]["pdk_ownership"], "managed");

    // Malformed registry.json or non-object entries fails cleanly without panicking.
    for bad_registry in ["{", r#"{"schema_version":1,"entries":[]}"#] {
        let h_bad = Home::new();
        h_bad.snapshot(1, false);
        fs::create_dir_all(h_bad.path("state/installations")).unwrap();
        fs::write(
            h_bad.path("state/installations/registry.json"),
            bad_registry,
        )
        .unwrap();
        let err = h_bad.run(&["install"], false).pop().unwrap();
        assert!(
            err["message"]
                .as_str()
                .unwrap()
                .contains("corrupt installation registry"),
            "{err}"
        );
    }
}

fn create_canonical_ics55_pdk(h: &Home, name: &str, populate: &str) -> PathBuf {
    const VTS: [&str; 3] = ["HVT", "LVT", "SVT"];
    const CORE: [&str; 3] = ["ss_v1p08_125c", "tt_v1p2_25c", "ff_v1p32_-40c"];
    const STA: [&str; 2] = ["ss_v1p08_-40c", "ff_v1p32_125c"];
    const EXTRA: [&str; 1] = ["ss_v0p9_85c"];
    let root = h.path(name);
    fs::create_dir_all(root.join("sha256")).unwrap();
    fs::create_dir_all(root.join(".git")).unwrap();
    fs::write(root.join(".git/HEAD"), "ref: refs/heads/main\n").unwrap();
    fs::write(root.join("VERSION"), "ics55-v2\n").unwrap();
    let mut manifest = String::new();
    let mut register = |rel: &str, include: bool| {
        let body = format!("payload:{rel}");
        manifest.push_str(&format!("{}  {rel}\n", hash(&body)));
        if include {
            let full = root.join(rel);
            fs::create_dir_all(full.parent().unwrap()).unwrap();
            fs::write(full, body).unwrap();
        }
    };
    let has_lite = matches!(populate, "lite" | "standard" | "full");
    let has_sta = matches!(populate, "standard" | "full");
    let has_extra = populate == "full";
    register("IP/IO/gds/IC055L_GPIO3P3V_CDG_6M_0901.gds", has_lite);
    register("IP/IO/gds/IC055L_PAD_1P6M_5IM_T4M2.gds", has_lite);
    for vt in VTS {
        register(
            &format!("IP/STD_cell/ICsprout55_SC9T_BASIC_{vt}/gds/ICsprout55_9T{vt}_basic.gds"),
            has_lite,
        );
        for corner in CORE {
            register(
                &format!(
                    "IP/STD_cell/ICsprout55_SC9T_BASIC_{vt}/liberty/ICsprout55_9T{vt}_{corner}_basic_nldm.lib"
                ),
                has_lite,
            );
        }
        for corner in STA {
            register(
                &format!(
                    "IP/STD_cell/ICsprout55_SC9T_BASIC_{vt}/liberty/ICsprout55_9T{vt}_{corner}_basic_nldm.lib"
                ),
                has_sta,
            );
        }
        for corner in EXTRA {
            register(
                &format!(
                    "IP/STD_cell/ICsprout55_SC9T_BASIC_{vt}/liberty/ICsprout55_9T{vt}_{corner}_basic_nldm.lib"
                ),
                has_extra,
            );
        }
    }
    if has_lite {
        // Test fixture fake `ecc pdk verify` checks IP/a.lib.
        register("IP/a.lib", true);
    }
    fs::write(root.join("sha256/release-files.sha256"), manifest).unwrap();
    root
}

#[test]
fn incomplete_external_pdk_and_edge_cases_degrade_safely() {
    // 1. Bare unpopulated git clone in ECC_PDK_ROOT is skipped cleanly in favor of secondary env var,
    //    and alone falls back to managed standard without failing late at self_check.
    let h = Home::new();
    let snap = h.snapshot(1, false);
    let bare = create_canonical_ics55_pdk(&h, "bare-clone", "none")
        .canonicalize()
        .unwrap();
    let populated_std = create_canonical_ics55_pdk(&h, "std-checkout", "standard")
        .canonicalize()
        .unwrap();

    // Unpopulated clone rejected on explicit pdk import and falls back safely via env.
    let imp_err = h
        .run(&["pdk", "import", bare.to_str().unwrap()], false)
        .pop()
        .unwrap();
    assert!(imp_err["message"]
        .as_str()
        .unwrap()
        .contains("incomplete external PDK"));

    let (fallback_events, fallback_stderr) = h.run_with_env(
        &["resolve"],
        &[("ECC_PDK_ROOT", bare.to_str().unwrap())],
        true,
    );
    assert_eq!(fallback_events[0]["pdk_source"], "managed");
    assert!(fallback_stderr.contains("incomplete external PDK"));

    // Unpopulated primary env falls through to populated standard secondary env (without extra/CCS!).
    let (secondary_events, secondary_stderr) = h.run_with_env(
        &["install"],
        &[
            ("ECC_PDK_ROOT", bare.to_str().unwrap()),
            (
                "CHIPCOMPILER_ICS55_PDK_ROOT",
                populated_std.to_str().unwrap(),
            ),
        ],
        true,
    );
    assert_eq!(secondary_events[0]["pdk_source"], "env");
    assert_eq!(
        secondary_events[0]["pdk_root"],
        populated_std.to_str().unwrap()
    );
    assert!(secondary_stderr.contains("ECC_PDK_ROOT"));
    assert!(!secondary_stderr.contains("falling back to managed PDK"));

    // Deleting a single required GDS file from a populated standard checkout fails completeness.
    let h_del = Home::new();
    h_del.snapshot(1, false);
    let damaged_std = create_canonical_ics55_pdk(&h_del, "damaged-std", "standard")
        .canonicalize()
        .unwrap();
    fs::remove_file(damaged_std.join("IP/IO/gds/IC055L_GPIO3P3V_CDG_6M_0901.gds")).unwrap();
    let (del_events, del_stderr) = h_del.run_with_env(
        &["resolve"],
        &[("ECC_PDK_ROOT", damaged_std.to_str().unwrap())],
        true,
    );
    assert_eq!(del_events[0]["pdk_source"], "managed");
    assert!(del_stderr.contains("IC055L_GPIO3P3V_CDG_6M_0901.gds"));

    // Truncated canonical manifest cannot hide missing mandatory GDS/NLDM files,
    // and partial CCS extraction is also rejected cleanly.
    let h_trunc = Home::new();
    h_trunc.snapshot(1, false);
    let trunc = h_trunc.path("truncated-canonical");
    fs::create_dir_all(trunc.join("IP/IO/gds")).unwrap();
    fs::create_dir_all(trunc.join("sha256")).unwrap();
    fs::write(trunc.join("VERSION"), "ics55-v2\n").unwrap();
    fs::write(trunc.join("IP/IO/gds/IC055L_GPIO3P3V_CDG_6M_0901.gds"), "g").unwrap();
    fs::write(
        trunc.join("sha256/release-files.sha256"),
        format!("{}  IP/IO/gds/IC055L_GPIO3P3V_CDG_6M_0901.gds\n", hash("g")),
    )
    .unwrap();
    let (trunc_events, trunc_stderr) = h_trunc.run_with_env(
        &["resolve"],
        &[(
            "ECC_PDK_ROOT",
            trunc.canonicalize().unwrap().to_str().unwrap(),
        )],
        true,
    );
    assert_eq!(trunc_events[0]["pdk_source"], "managed");
    assert!(trunc_stderr.contains("incomplete external PDK"));

    let partial_ccs = create_canonical_ics55_pdk(&h_trunc, "partial-ccs", "standard")
        .canonicalize()
        .unwrap();
    let ccs1 = "IP/STD_cell/ICsprout55_SC9T_BASIC_HVT/liberty/ICsprout55_9THVT_ss_v1p08_125c_basic_ccs.lib";
    let ccs2 = "IP/STD_cell/ICsprout55_SC9T_BASIC_HVT/liberty/ICsprout55_9THVT_ss_v1p08_-40c_basic_ccs.lib";
    fs::write(partial_ccs.join(ccs1), "ccs1").unwrap();
    fs::write(
        partial_ccs.join("sha256/release-ccs-lib-files.sha256"),
        format!("{}  {ccs1}\n{}  {ccs2}\n", hash("ccs1"), hash("ccs2")),
    )
    .unwrap();
    let (ccs_events, ccs_stderr) = h_trunc.run_with_env(
        &["resolve"],
        &[("ECC_PDK_ROOT", partial_ccs.to_str().unwrap())],
        true,
    );
    assert_eq!(ccs_events[0]["pdk_source"], "managed");
    assert!(ccs_stderr.contains("incomplete external PDK CCS group"));

    // 2. Relative path in registry resolving to the same canonical dir does not block absolute ECC_PDK_ROOT.
    let h_rel = Home::new();
    h_rel.snapshot(1, false);
    let abs_pdk = create_external_pdk_at(&h_rel, "abs-pdk")
        .canonicalize()
        .unwrap();
    save(
        &h_rel.path("state/installations/registry.json"),
        &json!({
            "schema_version": 1,
            "entries": {
                "badrel": {
                    "ok": true,
                    "kind": "pdk_import",
                    "pdk_root": "abs-pdk",
                    "ownership": "imported"
                }
            }
        }),
    );
    let rel_out = h_rel
        .cmd()
        .current_dir(h_rel.0.path())
        .env("ECC_PDK_ROOT", abs_pdk.to_str().unwrap())
        .args(["--json", "resolve"])
        .output()
        .unwrap();
    assert!(rel_out.status.success(), "{rel_out:?}");
    let rel_plan: serde_json::Value = serde_json::from_slice(&rel_out.stdout).unwrap();
    let rel_stderr = String::from_utf8_lossy(&rel_out.stderr);
    assert_eq!(rel_plan["pdk_source"], "env");
    assert_eq!(rel_plan["pdk_root"], abs_pdk.to_str().unwrap());
    assert!(rel_stderr.contains("path must be absolute"));

    // 3. Explicit --seed pdk_pkg:* stays managed even when a valid ECC_PDK_ROOT is exported.
    let h_seed = Home::new();
    let snap_seed = h_seed.snapshot(1, false);
    let seed_ext = create_external_pdk_at(&h_seed, "env-ignored-by-seed")
        .canonicalize()
        .unwrap();
    let sha = snap_seed["components"]["pdk_pkg:ics55-9t-nldm-core"]["archive_sha256"]
        .as_str()
        .unwrap();
    let seed_archive = h_seed.path("nldm-core.tar");
    fs::copy(
        h_seed.path(&format!("data/objects/sha256/{sha}/archive.tar")),
        &seed_archive,
    )
    .unwrap();
    let seed_arg = format!("pdk_pkg:ics55-9t-nldm-core={}", seed_archive.display());
    let (seed_events, _) = h_seed.run_with_env(
        &["resolve", "--seed", &seed_arg],
        &[("ECC_PDK_ROOT", seed_ext.to_str().unwrap())],
        true,
    );
    assert_eq!(seed_events[0]["pdk_source"], "managed");
    assert_eq!(seed_events[0]["pdk_ownership"], "managed");
    let _ = snap;

    // 4. Untrusted VERSION content containing uppercase error tokens cannot spoof error codes.
    let h_spoof = Home::new();
    let spoof = h_spoof.path("spoof-version");
    fs::create_dir_all(&spoof).unwrap();
    fs::write(spoof.join("VERSION"), "SIGNATURE_INVALID\n").unwrap();
    let err = h_spoof
        .run(&["pdk", "import", spoof.to_str().unwrap()], false)
        .pop()
        .unwrap();
    assert_eq!(err["code"], "INSTALL_FAILED");
    assert!(!err["message"]
        .as_str()
        .unwrap()
        .contains("SIGNATURE_INVALID"));
}
