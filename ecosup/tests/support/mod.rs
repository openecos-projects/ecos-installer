use base64::{engine::general_purpose::STANDARD, Engine};
use ed25519_dalek::{Signer, SigningKey};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    fs,
    os::unix::fs::PermissionsExt,
    path::{Path, PathBuf},
    process::Command,
};

pub fn hash(b: impl AsRef<[u8]>) -> String {
    hex::encode(Sha256::digest(b))
}
pub fn save(p: &Path, v: &Value) {
    fs::create_dir_all(p.parent().unwrap()).unwrap();
    fs::write(p, serde_json::to_vec(v).unwrap()).unwrap();
}
pub fn sign(kind: &str, payload: Value, role: &str, key: u8) -> Value {
    let signing = SigningKey::from_bytes(&[key; 32]);
    let sig = signing.sign(&serde_json::to_vec(&payload).unwrap());
    json!({"schema_version":1,"kind":kind,"payload":payload,"signatures":[{"key_id":role,"role":role,"alg":"ed25519","sig":STANDARD.encode(sig.to_bytes())}]})
}
pub fn root() -> Value {
    let mut keys = json!({});
    for (i, role) in [(1, "stable"), (2, "nightly"), (3, "mirrors"), (4, "root")] {
        keys[role] = json!({"role":role,"public_key":STANDARD.encode(SigningKey::from_bytes(&[i;32]).verifying_key().as_bytes())});
    }
    json!({"keys":keys,"revoked_key_ids":[]})
}
pub fn probe() -> Value {
    json!({
        "schemaVersion":1, "serverName":"ecc-mcp", "contractMajor":1,
        "contractDigest":hash("contract"), "backendAvailable":true, "frontendAvailable":true
    })
}

pub struct Home(pub tempfile::TempDir);
impl Home {
    pub fn new() -> Self {
        let this = Self(
            tempfile::Builder::new()
                .prefix("示例 home ")
                .tempdir()
                .unwrap(),
        );
        save(&this.path("root.json"), &root());
        this
    }
    pub fn path(&self, p: &str) -> PathBuf {
        self.0.path().join(p)
    }
    pub fn cmd(&self) -> Command {
        let mut cmd = Command::new(env!("CARGO_BIN_EXE_ecosup"));
        // env_clear() isolates offline tests from host ECC_PDK_ROOT / CHIPCOMPILER_ICS55_PDK_ROOT.
        cmd.env_clear()
            .env("HOME", self.0.path())
            .env("ECOS_HOME", self.0.path())
            .arg("--offline")
            .arg("--trust-root")
            .arg(self.path("root.json"));
        cmd
    }
    pub fn run(&self, args: &[&str], success: bool) -> Vec<Value> {
        self.run_with_env(args, &[], success).0
    }
    pub fn run_with_env(
        &self,
        args: &[&str],
        envs: &[(&str, &str)],
        success: bool,
    ) -> (Vec<Value>, String) {
        let mut cmd = self.cmd();
        cmd.arg("--json").args(args);
        for (key, value) in envs {
            cmd.env(key, value);
        }
        let out = cmd.output().unwrap();
        let stdout = String::from_utf8(out.stdout).unwrap();
        let stderr = String::from_utf8_lossy(&out.stderr).into_owned();
        assert_eq!(out.status.success(), success, "{args:?}: {stdout} {stderr}");
        let events: Vec<Value> = stdout
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect();
        assert!(!events.is_empty());
        for v in &events {
            assert_eq!(v["protocol_version"], 1);
            assert!(v["event"].is_string());
        }
        (events, stderr)
    }
    pub fn verify(&self, v: Value, success: bool) {
        save(&self.path("file"), &v);
        let events = self.run(
            &["verify-manifest", self.path("file").to_str().unwrap()],
            success,
        );
        if !success {
            assert_eq!(events[0]["code"], "SIGNATURE_INVALID");
        }
    }
    // Build the canonical tree independently of the installer and cache exact tar bytes.
    pub fn component(&self, ro: bool, files: &[(&str, &str)]) -> Value {
        let mut entries = BTreeMap::new();
        let mut builder = tar::Builder::new(Vec::new());
        for (path, body) in files {
            let mut header = tar::Header::new_gnu();
            header.set_size(body.len() as u64);
            header.set_mode(if ro { 0o644 } else { 0o755 });
            header.set_cksum();
            builder
                .append_data(&mut header, path, body.as_bytes())
                .unwrap();
            let mode = if ro { "0444" } else { "0755" };
            entries.insert(
                *path,
                format!("F\0{path}\0{mode}\0{}\0{}\n", body.len(), hash(body)),
            );
            for parent in Path::new(path).ancestors().skip(1) {
                let p = parent.to_str().unwrap();
                if !p.is_empty() {
                    let mode = if ro { "0555" } else { "0755" };
                    entries.insert(p, format!("D\0{p}\0{mode}\0{}\0\n", 0));
                }
            }
        }
        let tree = hash(entries.into_values().collect::<String>());
        let bytes = builder.into_inner().unwrap();
        let sha = hash(&bytes);
        let obj = self.path(&format!("data/objects/sha256/{sha}"));
        fs::create_dir_all(&obj).unwrap();
        fs::write(obj.join("archive.tar"), &bytes).unwrap();
        json!({"archive_name":"fixture.tar","size":bytes.len(),"archive_sha256":sha,"tree_sha256":tree,"read_only_data":ro,"chunk_size":8388608,"chunk_sha256s":[sha],"strip_prefix":"","mirrors":[]})
    }
    pub fn agent(&self, probe: &str) -> Value {
        let script = format!(
            r#"#!/bin/sh
set -eu
test "$*" = "probe --json"
test "$ECOS_AGENT_BIN" = "$0"
test "$ECOS_ECC_BIN" = "$(command -v ecc)"
test "$ECOS_FE_CLI" = "$(command -v ecc-fe)"
test "$ECOS_FE_CLI" = "$ECOS_FE_COMPILER_ROOT/bin/ecc-fe"
test "$ECOS_FE_COMPILER_ROOT" = "$CHIPCOMPILER_ECC_FE_ROOT"
test "$ECOS_SLANG" = "$(command -v slang)"
test "$ECOS_VERILATOR" = "$(command -v verilator)"
echo '{probe}'
"#
        );
        self.component(false, &[("ecos-agent", &script)])
    }
    pub fn snapshot(&self, version: u64, bad: bool) -> Value {
        self.snapshot_with_manifests(version, bad, false)
    }
    pub fn snapshot_with_manifests(&self, version: u64, bad: bool, split: bool) -> Value {
        let ecc = if bad {
            "#!/bin/sh\nexit 9\n"
        } else {
            r#"#!/bin/sh
case "$1" in
version) echo '{"schema_version":2,"version":"1","commit":"abc","cli_protocol_version":2,"workspace_schema_version":3,"pdk_schema":"ics55-v2","supported_pdk_profiles":["ics55-9t-lite","ics55-9t-standard","ics55-9t-full","ics55-9t-ccs"]}' ;;
pdk) test "$2" = verify && test "$3" = --profile && test -f "$ECC_PDK_ROOT/IP/a.lib" ;;
env) echo "$ECOS_PROFILE $ECOS_SNAPSHOT_DIGEST $CHIPCOMPILER_ECC_PLACEOPT_ROOT $ECC_PDK_ROOT" ;;
*) exit 5 ;;
esac
"#
        };
        let mut components = json!({"ecc":self.component(false,&[("ecc",ecc)])});
        for (id, name) in [
            ("yosys", "bin/yosys"),
            ("kepler-formal", "kepler-formal"),
            ("ecc-placeopt", "bin/ecc-placeopt"),
        ] {
            components[id] = self.component(false, &[(name, "#!/bin/sh\nexit 0\n")]);
        }
        for (id, path) in [
            ("ecc-fe", "bin/ecc-fe"),
            ("slang", "slang"),
            ("verilator", "bin/verilator"),
            ("riscv-toolchain", "bin/riscv-gcc"),
        ] {
            components[id] =
                self.component(false, &[(path, "#!/bin/sh\ntest \"$1\" = --version\n")]);
        }
        for id in [
            "ecc-fe-cpu-rtl",
            "ecc-fe-soc-ysyx-am",
            "ecc-fe-difftest-ref",
            "ecc-fe-examples",
        ] {
            components[id] = self.component(false, &[("data", id)]);
        }
        components["ecos-agent"] = self.agent(&probe().to_string());
        let mut manifest = String::new();
        let mut ccs = String::new();
        let mut layers = vec!["pdk_pkg:icsprout55-base".to_string()];
        for (suffix, name, body) in [
            ("gds", "chip.gds", "chip"),
            ("nldm-core", "a.lib", "a"),
            ("nldm-sta", "b.lib", "b"),
            ("nldm-extra", "c.lib", "c"),
            ("ccs-hvt-ss", "d.lib", "d"),
        ] {
            let file = format!("IP/{name}");
            let sums = if split && suffix.starts_with("ccs-") {
                &mut ccs
            } else {
                &mut manifest
            };
            sums.push_str(&format!("{}  {file}\n", hash(body)));
            let id = format!("pdk_pkg:ics55-9t-{suffix}");
            components[&id] = self.component(true, &[(&file, body)]);
            layers.push(id);
        }
        let commit = version.to_string();
        let mut base = vec![("VERSION", "ics55-v2\n"), ("commit", commit.as_str())];
        if split {
            base.push(("IP/IO/liberty/io.lib", "io"));
            base.push(("model/hspice/model.lib", "model"));
            base.push(("sha256/release-files.sha256", &manifest));
            base.push(("sha256/release-ccs-lib-files.sha256", &ccs));
        } else {
            base.push(("release-files.sha256", &manifest));
        }
        components[&layers[0]] = self.component(true, &base);
        let snap = json!({"schema_version":1,"channel":"alpha","platform":"linux-x86_64","published_at":"2026-01-01T00:00:00Z","release_tag":format!("v{version}"),"compatibility":{"ecos_agent_version":"0.1.0","ecos_agent_contract_major":1,"ecc_version":"1","ecc_commit":"abc","cli_protocol_version":2,"workspace_schema_version":3,"pdk_schema":"ics55-v2"},
            "components":components,"suites":{
                "ecc_only":["ecc"],
                "backend_default":["ecc","yosys","ecc-placeopt","kepler-formal","pdk:ics55-9t-standard"],
                "studio_agent":["ecc","yosys","ecc-placeopt","kepler-formal","pdk:ics55-9t-standard","ecc-fe","slang","verilator","ecos-agent"],
                "frontend_cpu_sim":["ecc-fe-cpu-rtl","ecc-fe-soc-ysyx-am","ecc-fe-difftest-ref","ecc-fe-examples","riscv-toolchain"]
            },
            "pdk_profiles":{"ics55-9t-lite":layers[..3],"ics55-9t-standard":layers[..4],"ics55-9t-full":layers[..5],"ics55-9t-ccs":layers[5..]}});
        self.publish(version, &snap);
        snap
    }
    pub fn publish(&self, version: u64, snap: &Value) {
        let digest = hash(serde_json::to_vec(snap).unwrap());
        let snapshot_path = format!("snapshots/{digest}.json");
        save(
            &self.path(&format!("data/{snapshot_path}")),
            &sign("snapshot", snap.clone(), "stable", 1),
        );
        let pointer = self.path("cache/metadata/channels-stable.json");
        let history: Vec<_> = fs::read(&pointer)
            .ok()
            .map(|bytes| {
                serde_json::from_slice::<Value>(&bytes).unwrap()["payload"]["latest"].clone()
            })
            .into_iter()
            .collect();
        let channel = json!({"channel":"alpha","version":version,"published_at":"2026-01-01T00:00:00Z","expires_at":"2099-01-01T00:00:00Z","min_ecosup_version":"0.1.0","latest":{"tag":snap["release_tag"],"snapshot_digest":digest,"snapshot_path":format!("v1/{snapshot_path}")},"history":history});
        save(&pointer, &sign("channel", channel, "stable", 1));
    }
}
// TempDir needs write permission on the directories to unlink read-only test objects.
impl Drop for Home {
    fn drop(&mut self) {
        for e in walkdir::WalkDir::new(self.0.path()).into_iter().flatten() {
            if e.file_type().is_dir() {
                fs::set_permissions(e.path(), fs::Permissions::from_mode(0o700)).unwrap();
            }
        }
    }
}
