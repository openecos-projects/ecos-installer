#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""End-to-end checks for the thin ecosup bootstrapper template."""

import argparse
import hashlib
import json
import os
import stat
import subprocess
import tempfile
from pathlib import Path

PLACEHOLDERS = {
    "INSTALLER_REVISION": "20261215",
    "ECC_VERSION": "0.1.0-alpha.13",
    "MIN_GLIBC_MAJOR": "2",
    "PDK_VERSION": "a90410c7261ea93774ec3fe680356db5f46cb151",
    "PLACEOPT_VERSION": "0.1.0",
    "PLACEOPT_ASSET_NAME": "ecc-placeopt-v0.1.0-linux-x86_64-cpu.tar.gz",
    "PLACEOPT_SHA256": "a" * 64,
    "PLACEOPT_URL": "https://github.com/openecos-projects/ecc-placeopt/releases/download/v0.1.0/ecc-placeopt-v0.1.0-linux-x86_64-cpu.tar.gz",
    "PLACEOPT_CNB_URL": "https://cnb.cool/ecoslab/ecc-placeopt/-/releases/download/v0.1.0/ecc-placeopt-v0.1.0-linux-x86_64-cpu.tar.gz",
    "SIZER_VERSION": "0.1.0-alpha",
    "KEPLER_VERSION": "0.5.0-nightly.20260929",
    "ECC_CNB_URL": "https://cnb.cool/ecoslab/ecc/-/releases/download/v0.1.0-alpha.13/ecc-cli-linux-x86_64.tar.gz",
    "OSS_CAD_CNB_URL": "https://cnb.cool/ecoslab/oss-cad-suite-build/-/releases/download/2026-10-14/oss-cad-suite-linux-x64-20261014.tgz",
    "SIZER_URL": "https://github.com/openecos-projects/ecc-sizer/releases/download/v0.1.0-alpha/ecc-sizer-0.1.0-alpha-linux-x64.tar.gz",
    "SIZER_CNB_URL": "https://cnb.cool/ecoslab/ecc-sizer/-/releases/download/v0.1.0-alpha/ecc-sizer-0.1.0-alpha-linux-x64.tar.gz",
    "KEPLER_URL": "https://github.com/openecos-projects/kepler-formal/releases/download/v0.5.0-nightly.20260929/kepler-formal-0.5.0-nightly.20260929-linux-x86_64.tar.gz",
    "KEPLER_CNB_URL": "https://cnb.cool/ecoslab/kepler-formal/-/releases/download/v0.5.0-nightly.20260929/kepler-formal-0.5.0-nightly.20260929-linux-x86_64.tar.gz",
}


def render(template: Path, out: Path) -> None:
    text = template.read_text(encoding="utf-8")
    schemas = [line for line in text.splitlines() if line.startswith("PDK_SCHEMA=")]
    if schemas != ['PDK_SCHEMA="ics55-v2"'] or "/v1/bootstrap/ecosup-linux-x86_64" not in text:
        raise ValueError("expected a signed 9T ecosup bootstrapper")
    for k, v in PLACEHOLDERS.items():
        text = text.replace(f"@{k}@", v)
    assert "@" not in text or "ecosup@" not in text
    for line in text.splitlines():
        assert not ("@" in line and any(f"@{k}@" in line for k in PLACEHOLDERS)), line
    out.write_text(text, encoding="utf-8")
    out.chmod(0o755)


def write_fake_curl(
    bin_dir: Path, payload_bytes: bytes, sha_text: str, fail_primary: bool = False
) -> Path:
    log_file = bin_dir / "curl.log"
    payload_file = bin_dir / "ecosup.payload"
    sha_file = bin_dir / "ecosup.sha256"
    payload_file.write_bytes(payload_bytes)
    sha_file.write_text(sha_text, encoding="utf-8")
    curl = bin_dir / "curl"
    curl.write_text(
        f"""#!/bin/sh
set -eu
out=""
url=""
prev=""
for a in "$@"; do
  if [ "$prev" = "-o" ]; then out="$a"; prev=""; continue; fi
  case "$a" in
    -o) prev="-o" ;;
    https://*) url="$a" ;;
  esac
done
printf '%s\\n' "$url" >> {str(log_file)!r}
if [ {1 if fail_primary else 0} -eq 1 ]; then
  case "$url" in
    https://release.openecos.com/*) exit 22 ;;
  esac
fi
case "$url" in
  *.sha256) cp {str(sha_file)!r} "$out" ;;
  *) cp {str(payload_file)!r} "$out" ;;
esac
""",
        encoding="utf-8",
    )
    curl.chmod(0o755)
    return log_file


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--template", required=True, type=Path)
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="ecos-bootstrap-e2e-") as td:
        tmp = Path(td)
        script = tmp / "ecc-installer.sh"
        render(args.template, script)

        # 1. Syntax check
        subprocess.check_call(["sh", "-n", str(script)])

        # Fake ecosup binary that records arguments
        args_log = tmp / "ecosup-args.log"
        fake_ecosup = f"""#!/bin/sh
if [ "$1" = pdk ]; then
    test "$*" = "pdk status --profile cli --json" || exit 2
    printf '%s\\n' "$STATUS"
    exit 0
fi
printf '%s\\n' "$*" >> {str(args_log)!r}
""".encode()
        good_sha = hashlib.sha256(fake_ecosup).hexdigest()

        # 2. Successful strict CN install forwards flags and writes ecc wrapper
        fake_bin = tmp / "fakebin-ok"
        fake_bin.mkdir()
        curl_log = write_fake_curl(fake_bin, fake_ecosup, f"{good_sha}  ecosup-linux-x86_64\n")
        xdg_bin = tmp / "xdg-bin"
        env = dict(
            os.environ,
            PATH=f"{fake_bin}:{os.environ['PATH']}",
            XDG_BIN_HOME=str(xdg_bin),
        )
        subprocess.check_call(
            ["sh", str(script), "--mirror", "cn", "--pdk-profile", "standard", "--nightly"],
            env=env,
        )
        urls = curl_log.read_text(encoding="utf-8").splitlines()
        assert all(u.startswith("https://release.openecos.com/") for u in urls), urls
        assert (xdg_bin / "ecosup").is_file()
        assert (xdg_bin / "ecc").is_file()
        wrapper = (xdg_bin / "ecc").read_text(encoding="utf-8")
        assert 'exec "${0%/*}/ecosup" exec --profile cli -- ecc "$@"' in wrapper
        recorded = args_log.read_text(encoding="utf-8").strip()
        assert recorded == "install --mirror cn --pdk-profile standard --nightly", recorded

        # 3. Bad SHA-256 must fail and preserve existing wrapper + ecosup
        fake_bin_bad = tmp / "fakebin-bad"
        fake_bin_bad.mkdir()
        write_fake_curl(fake_bin_bad, fake_ecosup, "0" * 64 + "  ecosup-linux-x86_64\n")
        env_bad = dict(env, PATH=f"{fake_bin_bad}:{os.environ['PATH']}")
        res = subprocess.run(
            ["sh", str(script), "--mirror", "cn"], env=env_bad, capture_output=True
        )
        assert res.returncode != 0
        assert (xdg_bin / "ecc").read_text(encoding="utf-8") == wrapper

        # 4. Offline mode reuses installed ecosup without invoking curl
        args_log.unlink()
        subprocess.check_call(["sh", str(script), "--offline", "--ecc-only"], env=env_bad)
        assert args_log.read_text(encoding="utf-8").strip() == "install --offline --ecc-only"

        # 5. Invalid mirror scheme rejected
        res_invalid = subprocess.run(
            ["sh", str(script), "--mirror", "http://insecure"], env=env, capture_output=True
        )
        assert res_invalid.returncode != 0

        # 6. Auto mode falls back to backup when primary fails
        fake_bin_fb = tmp / "fakebin-fb"
        fake_bin_fb.mkdir()
        fb_log = write_fake_curl(
            fake_bin_fb, fake_ecosup, f"{good_sha}  ecosup-linux-x86_64\n", fail_primary=True
        )
        env_fb = dict(env, PATH=f"{fake_bin_fb}:{os.environ['PATH']}", LANG="zh_CN.UTF-8")
        subprocess.check_call(["sh", str(script), "--mirror", "auto"], env=env_fb)
        fb_urls = fb_log.read_text(encoding="utf-8").splitlines()
        assert any(u.startswith("https://release.openecos.com/") for u in fb_urls), fb_urls
        assert any(
            u.startswith("https://openecos-projects.github.io/ecos-installer/") for u in fb_urls
        ), fb_urls

        # Legacy source flags affect both bootstrap routing and install arguments.
        for source, mirror, domain in [
            ("github", "global", "openecos-projects.github.io"),
            ("cnb", "cn", "release.openecos.com"),
            ("auto", "auto", "openecos-projects.github.io"),
        ]:
            for flags in (["--download-source", source], [f"--download-source={source}"]):
                curl_log.unlink(missing_ok=True)
                args_log.unlink(missing_ok=True)
                subprocess.check_call(
                    ["dash", script, "--seed", "ecc=/a b", *flags, "--nightly"],
                    env=dict(env, LANG="C"),
                )
                assert (
                    args_log.read_text().strip()
                    == f"install --mirror {mirror} --seed ecc=/a b --nightly"
                )
                assert curl_log.read_text().splitlines()[0].startswith(f"https://{domain}/")
        for flags in (
            ["--download-source"],
            ["--download-source=other"],
            ["--download-source", "github", "--mirror=cn"],
            ["--mirror", "global", "--download-source=cnb"],
        ):
            before = curl_log.read_bytes()
            res = subprocess.run(["dash", script, *flags], env=env, capture_output=True)
            assert res.returncode != 0 and b"--download-source" in res.stderr
            assert curl_log.read_bytes() == before
        args_log.unlink()
        subprocess.check_call(
            ["dash", script, "--offline", "--mirror=cn", "--download-source=cnb"], env=env
        )
        assert args_log.read_text().strip() == "install --offline --mirror=cn"

        # Only the current profile grants wrappers on a flagless upgrade.
        status = {
            "registry": {"entries": {"old": {"trees": {"ecos-agent": "old", "ecc-fe": "old"}}}},
            "pdk_root": 'a } "quoted" path',
            "trees": {"ecc": "hash"},
        }
        for flags, active in [
            ([], []),
            (["--with-agent"], []),
            ([], ["ecc-fe"]),
            ([], ["ecos-agent", "ecc-fe"]),
        ]:
            for name in ("ecos-agent", "ecc-fe"):
                (xdg_bin / name).unlink(missing_ok=True)
            status["trees"] = {name: "hash" for name in ["ecc", *active]}
            subprocess.check_call(
                ["bash", script, "--offline", *flags], env=dict(env, STATUS=json.dumps(status))
            )
            for name in ("ecos-agent", "ecc-fe"):
                wrapper_path = xdg_bin / name
                assert wrapper_path.exists() == (bool(flags) or name in active)
                if wrapper_path.exists():
                    assert stat.S_IMODE(wrapper_path.stat().st_mode) == 0o755
                    args_log.unlink()
                    subprocess.check_call([wrapper_path, "one argument", "--json"], env=env)
                    assert (
                        args_log.read_text().strip()
                        == f"exec --profile cli -- {name} one argument --json"
                    )

        status["trees"] = {"ecc": "hash"}
        minimal = dict(env, STATUS=json.dumps(status))
        agent, frontend = xdg_bin / "ecos-agent", xdg_bin / "ecc-fe"
        subprocess.check_call(["dash", script, "--offline", "--with-agent"], env=env)
        generated = frontend.read_bytes()
        subprocess.check_call(["dash", script, "--offline", "--ecc-only"], env=minimal)
        assert not agent.exists() and not frontend.exists()

        subprocess.check_call(["dash", script, "--offline", "--with-agent"], env=env)
        foreign = agent.read_bytes() + b"# user customization\n"
        agent.write_bytes(foreign)
        target = tmp / "foreign"
        target.write_bytes(generated)
        frontend.unlink()
        frontend.symlink_to(target)
        subprocess.check_call(["dash", script, "--offline", "--ecc-only"], env=minimal)
        assert agent.read_bytes() == foreign
        assert frontend.is_symlink() and target.read_bytes() == generated

    print("bootstrap-e2e: ALL CHECKS PASSED")


if __name__ == "__main__":
    main()
