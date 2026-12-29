use std::{fs, os::unix::fs::PermissionsExt, process::Command};
const SCRIPT: &str = concat!(
    env!("CARGO_MANIFEST_DIR"),
    "/../templates/ecc-installer.sh.in"
);
#[test]
fn bootstrap_checks_digest_forwards_flags_and_preserves_wrapper_on_failure() {
    let tmp = tempfile::Builder::new()
        .prefix("home 引导 ")
        .tempdir()
        .unwrap();
    let home = tmp.path();
    let write = |name: &str, data: &str| {
        let p = home.join(name);
        fs::write(&p, data).unwrap();
        fs::set_permissions(p, fs::Permissions::from_mode(0o755)).unwrap();
    };
    write(
        "curl",
        r#"#!/bin/sh
while [ "$1" != -o ]; do shift; done
echo "$3" >> "$HOME/urls"
case "$3" in
  *.sha256) sha256sum "$HOME/engine" > "$2" ;;
  *) cp "$HOME/engine" "$2" ;;
esac
"#,
    );
    write(
        "engine",
        r#"#!/bin/sh
if [ "$1" = pdk ]; then echo '{"trees":{"ecc":"digest"}}'; exit 0; fi
printf '%s\n' "$@" > "$HOME/args"
test -z "$FAIL"
"#,
    );
    let run = |args: &[&str], var: &str| {
        Command::new("sh")
            .arg(SCRIPT)
            .args(args)
            .env_clear()
            .env("HOME", home)
            .env("PATH", format!("{}:/usr/bin:/bin", home.display()))
            .env(var, "1")
            .output()
            .unwrap()
            .status
            .success()
    };
    write("old", "previous");
    fs::create_dir_all(home.join(".local/bin")).unwrap();
    fs::copy(home.join("old"), home.join(".local/bin/ecc")).unwrap();
    assert!(!run(&["--mirror", "cn"], "ECOSUP_SHA256"));
    assert!(!run(&["--mirror", "cn"], "FAIL"));
    assert_eq!(
        fs::read_to_string(home.join(".local/bin/ecc")).unwrap(),
        "previous"
    );
    assert!(run(
        &[
            "--mirror=cn",
            "--nightly",
            "--with-toolchain",
            "--managed-pdk",
            "--version",
            "v1",
            "--pdk-profile",
            "lite"
        ],
        "OK"
    ));
    assert_eq!(
        fs::read_to_string(home.join("args")).unwrap(),
        "install\n--mirror=cn\n--nightly\n--with-toolchain\n--managed-pdk\n--version\nv1\n--pdk-profile\nlite\n"
    );
    let urls = fs::read_to_string(home.join("urls")).unwrap();
    assert!(!urls.contains("github"));
    assert!(run(&["--offline", "--ecc-only"], "OK"));
    assert_eq!(fs::read_to_string(home.join("urls")).unwrap(), urls);
    assert!(Command::new(home.join(".local/bin/ecc"))
        .env_clear()
        .env("HOME", home)
        .arg("one argument")
        .status()
        .unwrap()
        .success());
    assert_eq!(
        fs::read_to_string(home.join("args")).unwrap(),
        "exec\n--profile\ncli\n--\necc\none argument\n"
    );
}
