"""Offline v1 integration tests. Real tar streams, hashing and Ed25519, no production credentials."""

import base64
import errno
import hashlib
import hmac
import http.client
import io
import json
import os
import re
import runpy
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import threading
import unittest
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError, URLError
from urllib.request import Request

import tomllib

NIX = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(NIX / "scripts"))
import envelope as env
import objects
import pdk
import publish
import snapshot
from publish_bootstrap import publish_bootstrap


def archive(files, mode="w:gz"):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode=mode) as tar:
        for path, data in files.items():
            info = path if isinstance(path, tarfile.TarInfo) else tarfile.TarInfo(path)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def checksums(files):
    return "".join(f"{sha(data)}  {name}\n" for name, data in files.items()).encode()


class BootstrapPublication(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.site = Path(tmp.name)
        self.binary = self.site / "v1/bootstrap/ecosup-linux-x86_64"
        self.binary.parent.mkdir(parents=True)
        self.binary.write_bytes(b"bootstrap")
        self.checksum = self.binary.with_suffix(".sha256")
        self.checksum.write_bytes(f"{sha(b'bootstrap')}  {self.binary.name}\n".encode())

    def test_static_musl_bootstrap_checks_before_install(self):
        workflow = (NIX.parent / ".github/workflows/publish-ecosup.yml").read_text()
        self.assertNotIn("x86_64-unknown-linux-gnu", workflow)
        build, install, _ = workflow.partition("install -Dm755 ecosup")
        self.assertTrue(install)
        target = "x86_64-unknown-linux-musl"
        self.assertIn("apt-get install -y --no-install-recommends musl-tools", build)
        self.assertIn("CC_x86_64_unknown_linux_musl: musl-gcc", build)
        self.assertIn('RUSTFLAGS: "-C target-feature=+crt-static"', build)
        self.assertIn(f"rustup target add {target}", build)
        self.assertIn(f"cargo build --locked --release --target {target}", build)
        self.assertIn(f"cd target/{target}/release", build)
        self.assertIn("readelf -l ecosup > program-headers", build)
        self.assertIn("if grep -q INTERP program-headers; then exit 1; fi", build)
        self.assertIn("strings ecosup > binary-strings", build)
        self.assertIn(
            "if grep -qiE 'GNU C Library|GLIBC_[0-9]' binary-strings; then exit 1; fi", build
        )
        self.assertIn(
            './ecosup --ecos-home "$smoke_home" --mirror cn --json resolve --channel alpha', build
        )
        self.assertIn('if (( status >= 128 )); then exit "$status"; fi', build)
        self.assertIn("""jq -e -s 'length > 0' "$smoke_home/resolve.out" >/dev/null""", build)

    def test_rolling_release_creates_then_replaces_both_assets(self):
        workflow = (NIX.parent / ".github/workflows/publish-ecosup.yml").read_text()
        step = workflow.split("- name: Publish rolling Studio bootstrap", 1)[1].split(
            "      - name:", 1
        )[0]
        script = textwrap.dedent(step.split("run: |", 1)[1])
        # Exercise both paths without contacting GitHub or using credentials.
        mock = r"""
        gh() {
            if [ "$2" = view ]; then test -f published; return; fi
            printf '%s\n' "$@"
            touch published
        }
        """
        for action in ["create", "upload"]:
            args = subprocess.check_output(
                ["bash", "-c", mock + script],
                cwd=self.binary.parent,
                env={"GITHUB_SHA": "fixture"},
                text=True,
            ).splitlines()
            self.assertEqual(args[:3], ["release", action, "ecosup-bootstrap"])
            self.assertIn(self.binary.name, args)
            self.assertIn(self.checksum.name, args)
            if action == "create":
                self.assertIn("--prerelease", args)
                self.assertIn("--latest=false", args)
            else:
                self.assertIn("--clobber", args)

    @patch("publish.transfer")
    @patch("objects.urlopen")
    def test_anonymous_readback_of_both_pages_files(self, request, transfer):
        for corrupt in (None, self.binary, self.checksum):
            writes = []

            def upload(provider, key, path):
                self.assertEqual(provider, "cn-oss")
                self.assertEqual(self.site / key, path)
                writes.append(path)

            def download(req, timeout):
                self.assertIsInstance(req, Request)
                user_agent = req.get_header("User-agent")
                self.assertEqual(user_agent, objects.USER_AGENT)
                self.assertNotIn("Python-urllib", user_agent)
                self.assertIsNone(req.get_header("Authorization"))
                self.assertIsNone(req.get_header("Cookie"))
                url = req.full_url
                path = writes[-1]
                self.assertEqual(
                    url, "https://release.openecos.com/" + path.relative_to(self.site).as_posix()
                )
                data = io.BytesIO(b"corrupt" if path == corrupt else path.read_bytes())
                data.status = 200
                data.geturl = lambda: url
                return data

            transfer.side_effect = upload
            request.side_effect = download
            if corrupt:
                with self.assertRaisesRegex(ValueError, "mismatch"):
                    publish_bootstrap(self.site)
            else:
                publish_bootstrap(self.site)
            self.assertEqual(
                writes, [self.binary] if corrupt == self.binary else [self.binary, self.checksum]
            )

    @patch("objects.urlopen")
    def test_fetch_sends_explicit_user_agent_without_auth(self, mock_urlopen):
        payload = b"ecosup-binary-fixture"
        url = "https://release.openecos.com/v1/bootstrap/ecosup-linux-x86_64"

        def fake_open(req, timeout):
            self.assertIsInstance(req, Request)
            self.assertEqual(req.full_url, url)
            self.assertEqual(timeout, 120)
            ua = req.get_header("User-agent")
            self.assertEqual(ua, objects.USER_AGENT)
            self.assertNotIn("Python-urllib", ua)
            self.assertIsNone(req.get_header("Authorization"))
            self.assertIsNone(req.get_header("Cookie"))
            resp = io.BytesIO(payload)
            resp.status = 200
            resp.geturl = lambda: url
            return resp

        mock_urlopen.side_effect = fake_open
        info = objects.fetch(url, {"archive_sha256": sha(payload), "size": len(payload)})
        self.assertEqual(info["archive_sha256"], sha(payload))
        self.assertEqual(info["size"], len(payload))

    @patch("publish.transfer")
    def test_invalid_pair_fails_before_upload(self, transfer):
        for data in (b"", b"changed"):
            self.binary.write_bytes(data)
            with self.assertRaisesRegex(ValueError, "invalid bootstrap"):
                publish_bootstrap(self.site)
        transfer.assert_not_called()


class FetchRetries(unittest.TestCase):
    url = "https://example.com/tool.tar.gz"
    data = b"payload"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.output = Path(tmp.name) / "tool.tar.gz"
        self.expected = objects.hash_stream(io.BytesIO(self.data))
        self.request = self.enterContext(patch.object(objects, "urlopen"))
        self.sleep = self.enterContext(patch.object(objects, "sleep"))

    def response(self, data=data):
        response = io.BytesIO(data)
        response.status = 200
        response.geturl = lambda: self.url
        return response

    def error(self, code):
        return HTTPError(self.url, code, "error", {}, None)

    def test_fetch_permanent_http_errors(self):
        for code in (400, 403, 404, 501):
            with self.subTest(code=code):
                self.request.reset_mock()
                self.request.side_effect = self.error(code)
                with self.assertRaises(HTTPError) as error:
                    objects.fetch(self.url, self.expected)
                self.assertEqual(error.exception.code, code)
                self.request.assert_called_once()
                self.sleep.assert_not_called()

    def test_fetch_transient_errors(self):
        for error in (
            *(self.error(code) for code in (429, 500, 502, 503, 504, 520, 521, 522, 523, 524)),
            URLError("DNS failure"),
            TimeoutError(),
            http.client.IncompleteRead(b"partial"),
            ConnectionResetError(),
            ssl.SSLEOFError(),
        ):
            with self.subTest(error=error):
                self.request.reset_mock()
                self.sleep.reset_mock()
                self.request.side_effect = [error, self.response()]
                self.assertEqual(objects.fetch(self.url, self.expected), self.expected)
                self.assertEqual(self.request.call_count, 2)
                self.sleep.assert_called_once_with(1)

    def test_readback_has_one_retry_budget(self):
        delays = (1, 2, 4, 8, 15, 20, 30, 30, 30, 30, 30)
        for code in (404, 522):
            with self.subTest(code=code):
                self.request.reset_mock()
                self.sleep.reset_mock()
                self.request.side_effect = self.error(code)
                with self.assertRaises(HTTPError) as error:
                    objects.readback(self.url, self.expected)
                self.assertEqual(error.exception.code, code)
                self.assertEqual(self.request.call_count, len(delays) + 1)
                self.assertEqual(self.sleep.call_args_list, [call(d) for d in delays])

    def test_readback_injected_fetcher_and_sleep(self):
        fetch = Mock(side_effect=[URLError("offline"), self.expected])
        wait = Mock()
        actual = objects.readback(self.url, self.expected, fetcher=fetch, delays=(7,), sleep=wait)
        self.assertEqual(actual, self.expected)
        self.assertEqual(fetch.call_args_list, [call(self.url, self.expected)] * 2)
        wait.assert_called_once_with(7)
        self.sleep.assert_not_called()
        self.request.assert_not_called()

    def test_readback_never_retries_bad_bytes(self):
        for field, value in (
            ("archive_sha256", "a" * 64),
            ("size", 1),
            ("chunk_size", 1),
            ("chunk_sha256s", []),
        ):
            with self.subTest(field=field):
                self.request.reset_mock()
                self.request.return_value = self.response()
                with self.assertRaisesRegex(ValueError, f"{field} mismatch"):
                    objects.readback(self.url, self.expected | {field: value})
                self.request.assert_called_once()
                self.sleep.assert_not_called()

    def partial(self):
        response = self.response()
        response.read = Mock(side_effect=[b"longer than payload", http.client.IncompleteRead(b"")])
        return response

    def test_fetch_retries_truncated_content_length(self):
        def response(data):
            reply = self.response(data)
            reply.headers = {"Content-Length": " 10 "}
            return reply

        data = b"0123456789"
        expected = objects.hash_stream(io.BytesIO(data))
        self.request.side_effect = [response(data[:4]), response(data)]
        self.sleep.side_effect = lambda _: self.assertFalse(self.output.exists())
        self.assertEqual(objects.fetch(self.url, expected, self.output), expected)
        self.assertEqual(self.output.read_bytes(), data)
        self.assertEqual(self.request.call_count, 2)
        self.sleep.assert_called_once_with(1)

        self.request.reset_mock()
        self.sleep.reset_mock()
        self.request.side_effect = [response(b"x" * 10)]
        with self.assertRaisesRegex(ValueError, "archive_sha256 mismatch"):
            objects.fetch(self.url, expected, self.output)
        self.request.assert_called_once()
        self.sleep.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_fetch_restarts_partial_output(self):
        self.request.side_effect = [self.partial(), self.response()]
        self.sleep.side_effect = lambda _: self.assertFalse(self.output.exists())
        objects.fetch(self.url, self.expected, self.output)
        self.sleep.assert_called_once_with(1)
        self.assertEqual(self.output.read_bytes(), self.data)

    def test_fetch_removes_partial_output_on_exhaustion(self):
        self.request.side_effect = [self.partial() for _ in range(5)]
        with self.assertRaises(http.client.IncompleteRead):
            objects.fetch(self.url, self.expected, self.output)
        self.assertEqual(self.request.call_count, 5)
        self.assertEqual(self.sleep.call_args_list, [call(d) for d in (1, 2, 4, 8)])
        self.assertFalse(self.output.exists())

    def test_fetch_removes_corrupt_output(self):
        self.request.return_value = self.response(b"corrupt")
        with self.assertRaisesRegex(ValueError, "archive_sha256 mismatch"):
            objects.fetch(self.url, self.expected, self.output)
        self.assertFalse(self.output.exists())
        self.request.assert_called_once()
        self.sleep.assert_not_called()

    def test_output_open_failure_preserves_existing_file(self):
        self.output.write_bytes(b"previous")
        self.request.return_value = self.response()
        with (
            patch.object(Path, "open", side_effect=PermissionError),
            self.assertRaises(PermissionError),
        ):
            objects.fetch(self.url, self.expected, self.output)
        self.assertEqual(self.output.read_bytes(), b"previous")
        self.request.assert_called_once()
        self.sleep.assert_not_called()

    def test_output_write_failure_is_fatal(self):
        self.request.return_value = self.response()
        with patch.object(objects, "hash_stream", side_effect=OSError(errno.ENOSPC, "disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                objects.fetch(self.url, self.expected, self.output)
        self.assertFalse(self.output.exists())
        self.request.assert_called_once()
        self.sleep.assert_not_called()

    def test_output_open_timeout_is_fatal(self):
        error = OSError(errno.ETIMEDOUT, "NFS timeout")
        self.request.return_value = self.response()
        with (
            patch.object(Path, "open", side_effect=error),
            self.assertRaises(TimeoutError) as caught,
        ):
            objects.fetch(self.url, self.expected, self.output)
        self.assertIs(caught.exception, error)
        self.request.assert_called_once()
        self.sleep.assert_not_called()

    def test_output_write_and_close_errors_remove_partial_file_without_retry(self):
        for operation, error in (("write", TimeoutError()), ("close", BrokenPipeError())):
            with self.subTest(operation=operation):
                self.request.reset_mock()
                self.request.return_value = self.response()
                self.output.write_bytes(b"partial")
                dest = Mock()
                getattr(dest, operation).side_effect = error
                with (
                    patch.object(Path, "open", return_value=dest),
                    self.assertRaises(type(error)) as caught,
                ):
                    objects.fetch(self.url, self.expected, self.output)
                self.assertIs(caught.exception, error)
                dest.close.assert_called_once()
                self.assertFalse(self.output.exists())
                self.request.assert_called_once()
                self.sleep.assert_not_called()

    def test_unlink_timeout_stops_transport_retry(self):
        error = TimeoutError("NFS timeout")
        self.request.return_value = self.partial()
        with (
            patch.object(Path, "unlink", side_effect=error),
            self.assertRaises(TimeoutError) as caught,
        ):
            objects.fetch(self.url, self.expected, self.output)
        self.assertIs(caught.exception, error)
        self.request.assert_called_once()
        self.sleep.assert_not_called()

    def test_final_attempt_propagates_original_output_error(self):
        error = TimeoutError("NFS timeout")
        self.request.side_effect = [TimeoutError() for _ in objects.FETCH_DELAYS] + [
            self.response()
        ]
        with (
            patch.object(Path, "open", side_effect=error),
            self.assertRaises(TimeoutError) as caught,
        ):
            objects.fetch(self.url, self.expected, self.output)
        self.assertIs(caught.exception, error)


class GithubTransfer(unittest.TestCase):
    api_url = "https://api.github.com/repos/owner/repo/releases/assets/123"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.file = self.work / "tool.tar.gz"
        self.file.write_bytes(b"payload")
        gh = self.work / "gh"
        gh.write_text(
            r"""#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
with Path("requests").open("a") as log:
    print(*args, sep="\t", file=log)
state = Path("release.json")
if args[:2] == ["release", "view"]:
    rc = int(os.environ["VIEW_RC"])
    print(state.read_text(), file=sys.stderr if rc else sys.stdout)
    sys.exit(rc)
if args[:2] == ["release", "create"]:
    sys.exit(0)

assets = json.loads(state.read_text()).get("assets") or []
if args[:3] == ["api", "-X", "DELETE"]:
    for asset in assets:
        if asset.get("apiUrl") == args[3] and asset.get("state") == "starter":
            assets.remove(asset)
            break
    else:
        sys.exit("unknown starter asset")
elif args[:2] == ["release", "upload"]:
    name = Path(args[-1]).name
    if any(asset.get("name") == name for asset in assets):
        sys.exit("duplicate asset name")
    assets.append({"name": name, "state": "uploaded"})
else:
    sys.exit("unexpected gh command")
state.write_text(json.dumps({"assets": assets}))
"""
        )
        gh.chmod(0o755)

    def run_gh(self, view, rc=0, key="tag/tool.tar.gz"):
        log = self.work / "requests"
        log.write_text("")
        (self.work / "release.json").write_text(view)
        result = subprocess.run(
            ["bash", objects.TRANSFER, "global-github", key, self.file],
            cwd=self.work,
            env=dict(
                PATH=f"{self.work}:{os.environ['PATH']}",
                GITHUB_REPOSITORY="owner/repo",
                GITHUB_SHA="commit",
                VIEW_RC=str(rc),
            ),
            capture_output=True,
            text=True,
        )
        return result, [line.split("\t") for line in log.read_text().splitlines()]

    def test_release_asset_states(self):
        for view, rc, action in (
            ("release not found", 1, "create"),
            ("HTTP 404", 1, "create"),
            ("Not Found", 1, "create"),
            ('{"assets":[{"name":"other.tar.gz","state":"uploaded"}]}', 0, "upload"),
            ('{"assets":null}', 0, "upload"),
            ('{"assets":[{"name":"tool.tar.gz","state":"starter"}]}', 0, "fail"),
            ('{"assets":[{"name":"tool.tar.gz","state":"uploaded"}]}', 0, None),
            ('{"assets":[{"name":"tool.tar.gz"}]}', 0, None),
            ("HTTP 500", 1, "fail"),
            ("authentication failed", 1, "fail"),
            ("invalid JSON", 0, "fail"),
        ):
            with self.subTest(view=view):
                result, commands = self.run_gh(view, rc)
                self.assertEqual(result.returncode == 0, action != "fail", result.stderr)
                args = ["tag", "--repo", "owner/repo"]
                expected = [["release", "view", *args, "--json", "assets"]]
                if action == "create":
                    expected.append(
                        [
                            "release",
                            "create",
                            *args,
                            "--target",
                            "commit",
                            "--prerelease",
                            "--title",
                            "tag",
                            "--notes",
                            "Immutable ECOS component",
                            str(self.file),
                        ]
                    )
                elif action == "upload":
                    expected.append(["release", "upload", *args, str(self.file)])
                elif rc:
                    self.assertIn(view, result.stderr)
                self.assertEqual(commands, expected)

    def test_delete_all_starters_before_upload(self):
        urls = [self.api_url, self.api_url + "4"]
        assets = [{"name": self.file.name, "state": "starter", "apiUrl": url} for url in urls]
        result, commands = self.run_gh(json.dumps({"assets": assets}))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            commands,
            [
                ["release", "view", "tag", "--repo", "owner/repo", "--json", "assets"],
                *[["api", "-X", "DELETE", url] for url in urls],
                ["release", "upload", "tag", "--repo", "owner/repo", str(self.file)],
            ],
        )

    def test_validate_all_matches_before_deleting(self):
        starter = {"name": self.file.name, "state": "starter", "apiUrl": self.api_url}
        for other, rc in (
            ({"state": "uploaded"}, 0),
            ({"state": "unknown"}, 1),
            ({"apiUrl": self.api_url.replace("owner/repo", "owner/other")}, 1),
            ({"apiUrl": self.api_url + "?extra"}, 1),
            ({"apiUrl": 123}, 1),
        ):
            with self.subTest(other=other):
                result, commands = self.run_gh(json.dumps({"assets": [starter, starter | other]}))
                self.assertEqual(result.returncode, rc, result.stderr)
                self.assertTrue(result.stderr)
                self.assertEqual(
                    commands,
                    [["release", "view", "tag", "--repo", "owner/repo", "--json", "assets"]],
                )

    def test_invalid_key_fails_before_lookup(self):
        for key in ("tag", "tag/", "tag/sub/tool.tar.gz", "/tool.tar.gz"):
            with self.subTest(key=key):
                result, commands = self.run_gh("release not found", 1, key)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Invalid GitHub release key", result.stderr)
                self.assertEqual(commands, [])


class OssTransfer(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.log = self.work / "requests"
        self.file = self.work / "payload"
        self.file.write_bytes(b"payload")
        curl = self.work / "curl"
        curl.write_text(
            """#!/usr/bin/env bash
set -eu
read -ra replies <<< "$RESPONSES"
mapfile -t prior < "$REQUESTS"
IFS=$'\\t'
if [[ $* == *$'\\t@-\\t'* ]]; then
  read -r auth
  printf '%s\\t' "$auth" >> "$REQUESTS"
fi
echo "$*" >> "$REQUESTS"
reply="${replies[${#prior[@]}]}"
output=/dev/stdout
method=GET
while (($#)); do
  case "$1" in
    --output|-o) output="$2"; shift ;;
    --head) method=HEAD ;;
    -X) method="$2"; shift ;;
  esac
  shift
done
if [[ $method == PUT && $reply != 2* ]]; then
  printf 'R2 response body\\n' > "$output"
elif [[ $method == GET ]]; then
  printf '%s' "$GET_BODY" > "$output"
fi
printf '%s' "${reply%:*}"
if [[ $reply == *:* ]]; then exit "${reply#*:}"; fi
"""
        )
        curl.chmod(0o755)

    def curl_env(self, responses, body, delays=""):
        self.log.write_text("")
        return dict(
            os.environ,
            PATH=f"{self.work}:{os.environ['PATH']}",
            R2_ACCESS_KEY_ID="test",
            R2_ACCESS_KEY_SECRET="secret",
            R2_BUCKET="bucket",
            R2_ENDPOINT="https://r2.example",
            REQUESTS=str(self.log),
            RESPONSES=responses,
            GET_BODY=body,
            TMPDIR=str(self.work),
            R2_RETRY_DELAYS=delays,
            R2_READBACK_DELAYS=delays,
            R2_CONNECT_TIMEOUT="",
            R2_SPEED_TIME="",
            R2_SPEED_LIMIT="",
        )

    def assert_timeouts(self, args, connect="30", seconds="60", limit="1024"):
        self.assertEqual(args[args.index("--connect-timeout") + 1], connect)
        self.assertEqual(args[args.index("--speed-time") + 1], seconds)
        self.assertEqual(args[args.index("--speed-limit") + 1], limit)

    def run_oss(self, key, responses, *, probe=False, delays="", body="payload", provider="cn-oss"):
        # One HTTP status per request, optionally followed by :curl_exit_code.
        if probe:
            cmd = ["bash", objects.TRANSFER, "cn-oss-exists", key]
        else:
            cmd = ["bash", objects.TRANSFER, provider, key, self.file]
        result = subprocess.run(
            cmd,
            check=False,
            env=self.curl_env(responses, body, delays),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.stdout, "")
        requests = [line.split("\t") for line in self.log.read_text().splitlines()]
        for args in requests:
            self.assert_timeouts(args)
            if "PUT" in args:
                self.assertIn("Expect:", args)
            self.assertEqual(args[-1], f"https://r2.example/bucket/{key}")
            self.assertTrue(
                any(arg.startswith("x-amz-date: ") and arg.endswith("Z") for arg in args)
            )
            self.assertTrue(any(arg.startswith("x-amz-content-sha256: ") for arg in args))
            self.assertTrue(
                any(
                    arg.startswith("Authorization: AWS4-HMAC-SHA256 Credential=test/")
                    for arg in args
                )
            )
        self.assertEqual(list(self.work.glob("tmp.*")), [])
        return result, requests

    @patch("objects.subprocess.run")
    def test_exists_maps_probe_status(self, run):
        key = "v1/objects/sha256/hash/tool.tar.gz"
        cmd = ["bash", str(objects.TRANSFER), "cn-oss-exists", key]
        run.side_effect = [subprocess.CompletedProcess(cmd, rc) for rc in (0, 1, 2)]
        self.assertIs(objects.exists("cn-oss", key), True)
        self.assertIs(objects.exists("cn-oss", key), False)
        with self.assertRaises(subprocess.CalledProcessError) as error:
            objects.exists("cn-oss", key)
        self.assertEqual(error.exception.returncode, 2)
        self.assertEqual(error.exception.cmd, cmd)
        self.assertEqual(run.call_args_list, [call(cmd)] * 3)

    def test_origin_head_and_conditional_put(self):
        key = "v1/objects/sha256/hash/tool.tar.gz"
        for status, curl_rc, expected in (
            ("200", 0, 0),
            ("404", 0, 1),
            ("403", 0, 2),
            ("500", 0, 2),
            ("000", 0, 2),
            ("404", 28, 2),
        ):
            for probe in (True, False):
                with self.subTest(status=status, curl_rc=curl_rc, probe=probe):
                    upload = not probe and expected == 1
                    replies = f"{status}:{curl_rc}" + (" 200" if upload else "")
                    result, requests = self.run_oss(key, replies, probe=probe)
                    self.assertEqual(result.returncode, 0 if upload else expected, result.stderr)
                    if expected == 2:
                        self.assertIn("R2 HEAD", result.stderr)
                    self.assertEqual(len(requests), 2 if upload else 1)
                    head = requests[0]
                    self.assertIn("--head", head)
                    self.assertNotIn("-X", head)
                    self.assertIn("%{http_code}", head)
                    if upload:
                        self.assertIn("PUT", requests[1])
                        self.assertIn("Content-Type: application/octet-stream", requests[1])
                        self.assertIn("If-None-Match: *", requests[1])
                        self.assertIn(
                            "Cache-Control: public, max-age=31536000, immutable", requests[1]
                        )

    def test_head_retries(self):
        for replies, rc, attempts in (
            ("522 000:92 200", 0, 3),
            ("503 200", 0, 2),
            ("503 404", 1, 2),
            ("000:28 200", 0, 2),
            ("429 500 502", 2, 3),
            ("403", 2, 1),
            ("404", 1, 1),
            ("000", 2, 1),
            ("000:60", 2, 1),
        ):
            with self.subTest(replies=replies):
                result, requests = self.run_oss("key", replies, probe=True, delays="0 0")
                self.assertEqual(result.returncode, rc, result.stderr)
                self.assertEqual(len(requests), attempts)
                for args in requests:
                    self.assertIn("--head", args)
                if rc == 2:
                    self.assertIn("R2 HEAD", result.stderr)

    def test_immutable_put_retries(self):
        for replies, rc, attempts in (
            ("522 000:92 200", 0, 3),
            ("503 200", 0, 2),
            ("000:56 201", 0, 2),
            ("429 504 204", 0, 3),
            ("503 503 503", 1, 3),
            ("412:28", 1, 1),
            ("403", 1, 1),
        ):
            with self.subTest(replies=replies):
                result, requests = self.run_oss("v1/objects/key", f"404 {replies}", delays="0 0")
                self.assertEqual(result.returncode, rc, result.stderr)
                head, *puts = requests
                self.assertIn("--head", head)
                self.assertEqual(len(puts), attempts)
                for args in puts:
                    self.assertIn("PUT", args)
                    self.assertIn("If-None-Match: *", args)
                if rc:
                    self.assertIn(f"HTTP {replies.split()[-1].split(':')[0]}", result.stderr)
                    self.assertIn("R2 response body", result.stderr)

    def test_immutable_create_races(self):
        for conflict in (409, 412):
            for replies, body, expected in (
                ("200", "payload", 0),
                ("200", "different", 1),
                ("403", "payload", 1),
                ("503 200", "payload", 0),
                ("200:18 200:18", "payload", 1),
            ):
                with self.subTest(conflict=conflict, replies=replies, body=body):
                    result, requests = self.run_oss(
                        "v1/objects/key", f"404 {conflict} {replies}", delays="0", body=body
                    )
                    self.assertEqual(result.returncode, expected, result.stderr)
                    head, put, *gets = requests
                    self.assertIn("--head", head)
                    self.assertIn("PUT", put)
                    self.assertIn("R2 response body", result.stderr)
                    self.assertEqual(len(gets), len(replies.split()))
                    for args in gets:
                        self.assertNotIn("PUT", args)
                        self.assertNotIn("--head", args)

    def test_signed_origin_get(self):
        key = "v1/mirrors.json"
        result, requests = self.run_oss(
            key, "522 200:92 200", provider="cn-oss-get", delays="0 0", body="origin\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(requests), 3)
        self.assertEqual(self.file.read_bytes(), b"origin\n")
        for args in requests:
            self.assertNotIn("--head", args)
            self.assertNotIn("PUT", args)

    def test_create_only_routes(self):
        for key, content_type in (
            ("v1/mirrors.json", "application/json"),
            ("v1/bootstrap/ecosup", "application/octet-stream"),
            ("v1/bootstrap/ecosup.sha256", "text/plain"),
        ):
            for status, rc in (("201", 0), ("409", 3), ("412", 3)):
                with self.subTest(key=key, status=status):
                    result, requests = self.run_oss(key, status, provider="cn-oss-create")
                    self.assertEqual(result.returncode, rc, result.stderr)
                    (put,) = requests
                    self.assertIn("PUT", put)
                    self.assertIn(f"Content-Type: {content_type}", put)
                    self.assertIn("Cache-Control: no-cache", put)
                    self.assertIn("If-None-Match: *", put)
        for key in ("v1/objects/key", "v1/snapshots/hash.json"):
            result, requests = self.run_oss(key, "404 412 200", provider="cn-oss-create")
            self.assertEqual(result.returncode, 0, result.stderr)
            head, put, get = requests
            self.assertIn("--head", head)
            self.assertIn("If-None-Match: *", put)
            self.assertNotIn("PUT", get)

    def test_interrupted_transfers_preserve_caller_trap(self):
        # Signal the subshell that owns the temporary file during retry backoff.
        setup = """
        trap 'echo caller' EXIT
        sleep() { kill -s "$SIGNAL" "$BASHPID"; }
        source "$0"
        """
        for signal, rc in (("INT", 130), ("TERM", 143)):
            for key, responses in (
                ("v1/mirrors.json", "522"),
                ("v1/objects/key", "404 412 522"),
                ("stdout", "522"),
            ):
                with self.subTest(signal=signal, key=key):
                    script = objects.TRANSFER
                    command = setup
                    if key == "stdout":
                        script = NIX / "scripts/r2-lib.sh"
                        command += "get_signed key"
                    result = subprocess.run(
                        ["bash", "-ec", command, script, "cn-oss", key, self.file],
                        env=self.curl_env(responses, "data", "1") | dict(SIGNAL=signal),
                        capture_output=True,
                    )
                    self.assertEqual(result.returncode, rc, result.stderr)
                    self.assertEqual(result.stdout, b"caller\n")
                    self.assertFalse(list(self.work.glob("tmp.*")))

    def test_public_readback_default_delays(self):
        delays = [1, 2, 4, 8, 15, 30, 30, 30, 30, 30, 30]
        env = self.curl_env("404 " * len(delays) + "200", "data")
        del env["R2_READBACK_DELAYS"]
        result = subprocess.run(
            [
                "bash",
                "-c",
                'source "$0"; sleep() { echo "$1"; }; _r2_fetch_public https://public/key "$1"',
                NIX / "scripts/r2-lib.sh",
                self.file,
            ],
            check=True,
            env=env,
            capture_output=True,
        )
        self.assertEqual(list(map(int, result.stdout.split())), delays)
        self.assertEqual(self.file.read_bytes(), b"data")

    def test_readback_retries_and_cleans_up(self):
        for public, replies, expected in (
            (True, "522 200:92 200", 0),
            (True, "404 520 524 200", 0),
            (True, "000:7 429 503 200", 0),
            (True, "404 404 404 404", 1),
            (True, "403", 1),
            (True, "000:60", 1),
            (False, "404", 1),
            (False, "200:18 500 200", 0),
            (False, "200:18 403", 1),
        ):
            with self.subTest(public=public, replies=replies):
                dest = self.work / "download"
                command = '_r2_fetch_public https://public/key "$2"' if public else "get_signed key"
                result = subprocess.run(
                    [
                        "bash",
                        "-c",
                        'source "$1"; ' + command,
                        "test",
                        NIX / "scripts/r2-lib.sh",
                        dest,
                    ],
                    env=self.curl_env(replies, "data", "0 0 0")
                    | dict(R2_CONNECT_TIMEOUT="5", R2_SPEED_TIME="10", R2_SPEED_LIMIT="512"),
                    capture_output=True,
                )
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertEqual(len(self.log.read_text().splitlines()), len(replies.split()))
                for line in self.log.read_text().splitlines():
                    self.assert_timeouts(line.split("\t"), "5", "10", "512")
                self.assertEqual(result.stdout, b"data" if not public and not expected else b"")
                if public and not expected:
                    self.assertEqual(dest.read_bytes(), b"data")
                else:
                    self.assertFalse(dest.exists())
                self.assertFalse(list(self.work.glob("tmp.*")))

    def test_installer_checks_origin_before_readback(self):
        self.file.write_text('ECC_VERSION="1.2.3"\nINSTALLER_REVISION="1"\n')
        decide = self.work / "decide"
        decide.write_text(
            "#!/usr/bin/env bash\nif [[ -z $1 ]]; then echo advance; "
            'elif cmp -s "$1" "$2"; then echo keep; else exit 1; fi\n'
        )
        decide.chmod(0o755)
        for responses, rc, methods in (
            ("201 200 404 200 200", 0, ["PUT", "public", "HEAD", "PUT", "public"]),
            ("412 200 200 200 200 200", 0, ["PUT", "GET", "public", "HEAD", "GET", "public"]),
            ("200 200 200 200 403", 1, ["PUT", "public", "HEAD", "GET", "public"]),
            ("409 403", 1, ["PUT", "GET"]),
            ("403", 1, ["PUT"]),
            ("500", 1, ["PUT"]),
            ("200 200 503", 2, ["PUT", "public", "HEAD"]),
        ):
            with self.subTest(responses=responses):
                result = subprocess.run(
                    [
                        "bash",
                        "-c",
                        'source "$0"; script="$1"; shift; source "$script"',
                        NIX / "scripts/r2-lib.sh",
                        NIX / "scripts/publish-r2.sh",
                        self.file,
                    ],
                    env=self.curl_env(responses, self.file.read_text())
                    | dict(R2_PUBLIC_BASE="https://public.example", PUBLISH_DECIDE=str(decide)),
                    capture_output=True,
                )
                self.assertEqual(result.returncode, rc, result.stderr)
                actual = []
                for line in self.log.read_text().splitlines():
                    args = line.split("\t")
                    if args[-1].startswith("https://public.example/"):
                        self.assertNotIn("@-", args)
                        actual.append("public")
                    elif "--head" in args:
                        actual.append("HEAD")
                    else:
                        actual.append("PUT" if "PUT" in args else "GET")
                self.assertEqual(actual, methods)
                self.assertFalse(list(self.work.glob("tmp.*")))

    def test_registry_download_timeouts(self):
        source = "https://upstream.example/tool"
        mirror = "https://legacy.example/tool"
        info = dict(sha256=sha(b"payload"), size=7)
        assets = self.work / "assets.json"
        registry = self.work / "registry.json"
        env.write(assets, [dict(key="tool", url=source, **info)])
        env.write(registry, dict(cnb_url=mirror, **info))
        shell = """
            object_exists() { return 1; }
            put_object() { :; }
            _r2_fetch_public() {
              if [[ $1 == */registry.json ]]; then cp "$TOOL_REGISTRY" "$2"
              else printf '%s' "$GET_BODY" > "$2"
              fi
            }
            source "$0"
        """
        for settings in ({}, dict(R2_CONNECT_TIMEOUT="5", R2_SPEED_TIME="6", R2_SPEED_LIMIT="7")):
            with self.subTest(settings=settings):
                result = subprocess.run(
                    ["bash", "-c", shell, NIX / "scripts/publish-registry-r2.sh"],
                    env=self.curl_env("200 200", "payload")
                    | dict(
                        R2_PUBLIC_BASE="https://public.example",
                        FRONTEND_ASSETS=str(assets),
                        TOOL_REGISTRY=str(registry),
                    )
                    | settings,
                    capture_output=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                requests = [line.split("\t") for line in self.log.read_text().splitlines()]
                self.assertEqual(len(requests), 2)
                for args, url in zip(requests, (source, mirror)):
                    self.assertIn(url, args)
                    self.assert_timeouts(args, *settings.values())

    def test_snapshot_and_mutable_routes(self):
        result, requests = self.run_oss("v1/snapshots/hash.json", "404 200")
        self.assertEqual(result.returncode, 0, result.stderr)
        head, put = requests
        self.assertIn("--head", head)
        self.assertIn("PUT", put)
        self.assertIn("Content-Type: application/json", put)
        self.assertIn("If-None-Match: *", put)
        for key, content_type in (
            ("v1/channels/alpha.json", "application/json"),
            ("v1/bootstrap/ecosup", "application/octet-stream"),
            ("v1/bootstrap/ecosup.sha256", "text/plain"),
        ):
            with self.subTest(key=key):
                result, requests = self.run_oss(key, "200")
                self.assertEqual(result.returncode, 0, result.stderr)
                (put,) = requests
                self.assertIn("PUT", put)
                self.assertNotIn("--head", put)
                self.assertIn(f"Content-Type: {content_type}", put)
                self.assertIn("Cache-Control: no-cache", put)
                self.assertNotIn("If-None-Match: *", put)


class R2Handler(BaseHTTPRequestHandler):
    access_id = "local-r2-access-id"
    secret = 's3cr+et/with=eq"quote:colon$bang! ~'
    signed_headers = "host;x-amz-content-sha256;x-amz-date"

    @classmethod
    def authenticate(cls, method, path, headers, body_hash):
        payload = headers.get("x-amz-content-sha256")
        if not payload:
            return 400
        date = headers.get("x-amz-date", "")
        if payload != body_hash or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", date):
            return 403
        canonical = [method, path, ""]
        for name in cls.signed_headers.split(";"):
            canonical.append(f"{name}:{headers[name]}")
        canonical.extend(["", cls.signed_headers, payload])
        scope = date[:8] + "/auto/s3/aws4_request"
        message = "\n".join(["AWS4-HMAC-SHA256", date, scope, sha("\n".join(canonical).encode())])

        def mac(key, value):
            return hmac.new(key, value.encode(), hashlib.sha256).digest()

        day = mac(b"AWS4" + cls.secret.encode(), date[:8])
        signing = mac(mac(mac(day, "auto"), "s3"), "aws4_request")
        signature = mac(signing, message).hex()
        expected = (
            f"AWS4-HMAC-SHA256 Credential={cls.access_id}/{scope}, "
            f"SignedHeaders={cls.signed_headers}, Signature={signature}"
        )
        return 200 if hmac.compare_digest(headers.get("Authorization", ""), expected) else 403

    def handle_object(self):
        digest = hashlib.sha256()
        if self.command == "PUT":
            remaining = int(self.headers["Content-Length"])
            with tempfile.NamedTemporaryFile(dir=self.server.work, delete=False) as body:
                while remaining:
                    block = self.rfile.read(min(remaining, 65536))
                    if not block:
                        return self.send_error(400)
                    digest.update(block)
                    body.write(block)
                    remaining -= len(block)
        data = self.server.data
        status = self.authenticate(self.command, self.path, self.headers, digest.hexdigest())
        if status == 200:
            if self.command == "PUT":
                if "Expect" in self.headers:
                    status = 417
                elif self.headers.get("If-None-Match") == "*" and self.path in data:
                    status = 412
                else:
                    data[self.path] = Path(body.name)
            elif self.command == "HEAD" and self.server.head_status:
                status = self.server.head_status
            elif self.path not in data:
                status = 404
        self.server.requests.append((self.command, self.path, status))
        self.send_response(status)
        self.end_headers()
        if self.command == "GET" and status == 200:
            with data[self.path].open("rb") as src:
                shutil.copyfileobj(src, self.wfile, length=65536)

    do_HEAD = do_GET = do_PUT = handle_object

    def log_message(self, *args):
        pass


class R2SigV4Cryptographic(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.argv = self.work / "argv"
        for name in ("python3", "curl"):
            wrapper = self.work / name
            wrapper.write_text(
                '#!/usr/bin/env bash\nprintf "%s\\0" "$0" "$@" >> "$ARGV_LOG"\n'
                f'exec "{shutil.which(name)}" "$@"\n'
            )
            wrapper.chmod(0o755)
        self.env = dict(
            os.environ,
            PATH=f"{self.work}:{os.environ['PATH']}",
            ARGV_LOG=str(self.argv),
            R2_BUCKET="/bucket/",
            R2_ACCESS_KEY_ID=R2Handler.access_id,
            R2_ACCESS_KEY_SECRET=R2Handler.secret,
            R2_RETRY_DELAYS="",
            NO_PROXY="127.0.0.1",
            no_proxy="127.0.0.1",
        )

    def start_server(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), R2Handler)
        self.addCleanup(server.server_close)
        server.requests = []
        server.work = self.work
        server.data = {}
        server.head_status = None
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.shutdown)
        self.env["R2_ENDPOINT"] = f"http://127.0.0.1:{server.server_port}/"
        return server

    def shell(self, *args, rc=0):
        if args[0] == "transfer":
            cmd = ["bash", objects.TRANSFER, "cn-oss", *args[1:]]
        else:
            cmd = [
                "bash",
                "-euo",
                "pipefail",
                "-c",
                'source "$0"; "$@"',
                NIX / "scripts/r2-lib.sh",
                *args,
            ]
        result = subprocess.run(cmd, capture_output=True, env=self.env)
        self.assertEqual(result.returncode, rc, (args, result.stderr))
        return result.stdout

    def test_endpoint_and_signature(self):
        for endpoint, scheme, host in (
            (
                " https://ACC.R2.CloudflareStorage.com:443/ ",
                "https",
                "acc.r2.cloudflarestorage.com",
            ),
            ("acc.r2.cloudflarestorage.com", "https", "acc.r2.cloudflarestorage.com"),
            ("http://example.com:80", "http", "example.com"),
            ("HTTP://127.0.0.1:18080///", "http", "127.0.0.1:18080"),
            ("https://[2001:DB8::1]:8443", "https", "[2001:db8::1]:8443"),
        ):
            with self.subTest(endpoint=endpoint):
                self.env["R2_ENDPOINT"] = endpoint
                raw = self.shell("_r2_sign", "GET", "/a+b (x)/~", sha(b""))
                url, date, payload, auth = raw.decode("ascii").splitlines()
                path = "/bucket/a%2Bb%20%28x%29/~"
                self.assertEqual(url, f"{scheme}://{host}{path}")
                headers = {
                    "host": host,
                    "x-amz-date": date,
                    "x-amz-content-sha256": payload,
                    "Authorization": auth,
                }
                check = R2Handler.authenticate
                self.assertEqual(check("GET", path, headers, sha(b"")), 200)
                self.assertEqual(check("GET", path + "x", headers, sha(b"")), 403)
                self.assertEqual(check("GET", path, headers, sha(b"modified")), 403)
                del headers["x-amz-content-sha256"]
                self.assertEqual(check("GET", path, headers, sha(b"")), 400)

    def test_invalid_coordinates(self):
        for endpoint in (
            "ftp://example.com",
            "https://",
            "https://user:pass@host",
            "https://@host",
            "https://host/p",
            "host?query",
            "host#fragment",
            "https://host:65536",
            "",
        ):
            self.env["R2_ENDPOINT"] = endpoint
            self.assertEqual(self.shell("_r2_sign", "HEAD", "key", sha(b""), rc=1), b"")
        self.env["R2_ENDPOINT"] = "example.com"
        for bucket, key in (("/", "key"), ("a/b", "key"), ("bucket", "///")):
            self.env["R2_BUCKET"] = bucket
            self.assertEqual(self.shell("_r2_sign", "HEAD", key, sha(b""), rc=1), b"")

    def test_signed_round_trip_and_argv(self):
        server = self.start_server()
        source = self.work / "payload \\with spaces"
        dest = self.work / "download"
        for key, path in (
            ("/v1/objects/sha256/abc/a.bin", "/bucket/v1/objects/sha256/abc/a.bin"),
            (
                "v1/objects/sha256/abc/tool+1.0 (test).tar.gz",
                "/bucket/v1/objects/sha256/abc/tool%2B1.0%20%28test%29.tar.gz",
            ),
        ):
            self.shell("object_exists", key, rc=1)
            self.assertEqual(server.requests[-1], ("HEAD", path, 404))
            for body in (b"", bytes(range(256))):
                source.write_bytes(body)
                self.shell("put_object", key, source, "application/octet-stream", "no-cache", "0")
                self.assertEqual(server.data[path].read_bytes(), body)
                self.shell("object_exists", key)
                self.assertEqual(self.shell("get_signed", key), body)
                self.assertEqual(self.shell("get_signed", key, dest), b"")
                self.assertEqual(dest.read_bytes(), body)
            self.env["R2_ENDPOINT"] = f"HTTP://127.0.0.1:{server.server_port}///"
        server.head_status = 500
        self.shell("object_exists", key, rc=2)
        self.assertEqual(server.requests[-1], ("HEAD", path, 500))
        self.env["R2_ACCESS_KEY_SECRET"] = "wrong"
        self.assertEqual(self.shell("get_signed", key, dest, rc=1), b"")
        self.assertEqual(server.requests[-1], ("GET", path, 403))
        self.assertFalse(dest.exists())
        argv = self.argv.read_bytes()
        for name in (b"/python3", b"/curl"):
            self.assertIn(name + b"\0", argv)
        for value in (R2Handler.secret, R2Handler.secret.encode().hex(), R2Handler.access_id):
            self.assertNotIn(value.encode(), argv)

    def test_streamed_signed_round_trip(self):
        server = self.start_server()
        source = self.work / "large"
        dest = self.work / "download"
        key = "v1/bootstrap/large"
        block = bytes(range(256)) * 256
        expected = hashlib.sha256()
        with source.open("wb") as output:
            for _ in range(32):
                output.write(block)
                expected.update(block)
        with patch.dict(os.environ, self.env):
            objects.transfer("cn-oss-create", key, source)
            actual = objects.fetch_origin("cn-oss", key, dest)
        self.assertEqual(actual["size"], 2 * 1024**2)
        self.assertEqual(actual["archive_sha256"], expected.hexdigest())
        path = "/bucket/" + key
        self.assertEqual(server.requests, [("PUT", path, 200), ("GET", path, 200)])

    def test_conditional_put_races(self):
        server = self.start_server()
        source = self.work / "payload"
        source.write_bytes(b"original")
        key = "v1/objects/key"
        path = "/bucket/" + key
        self.shell("transfer", key, source)
        self.assertEqual(server.requests, [("HEAD", path, 404), ("PUT", path, 200)])
        # Simulate another creator winning after each successful absence probe.
        server.head_status = 404
        for body, rc in ((b"original", 0), (b"changed", 1)):
            source.write_bytes(body)
            self.shell("transfer", key, source, rc=rc)
            self.assertEqual(
                server.requests[-3:], [("HEAD", path, 404), ("PUT", path, 412), ("GET", path, 200)]
            )
            self.assertEqual(server.data[path].read_bytes(), b"original")


class Publication(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = {"keys": {}}
        cls.keys = {}
        for role in ("stable", "nightly", "mirrors"):
            key = Path(cls.tmp.name) / role
            subprocess.run(["openssl", "genpkey", "-algorithm", "ED25519", "-out", key], check=True)
            raw = subprocess.check_output(
                ["openssl", "pkey", "-in", key, "-pubout", "-outform", "DER"]
            )[-32:]
            cls.root["keys"][role] = {"role": role, "public_key": base64.b64encode(raw).decode()}
            cls.keys[role] = (role, key)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.config = env.load(publish.MIRRORS)
        self.site = self.work / "site"
        self.assets = self.work / "assets"
        self.assets.mkdir()
        self.remote = {}
        self.puts = []

    def fetch(self, url, expected, output=None):
        objects.https(url)
        if url not in self.remote:
            raise HTTPError(url, 404, "missing", {}, None)
        data = self.remote[url]
        actual = objects.hash_stream(io.BytesIO(data))
        objects.check(actual, expected)
        if output:
            output.write_bytes(data)
        return actual

    def transfer(self, mid, key, path):
        url = self.config["mirrors"][mid]["base_url"] + "/" + key
        if mid == "cn-oss":
            if key.startswith(("v1/objects/", "v1/snapshots/")) and url in self.remote:
                return
        elif mid == "global-github" and url in self.remote:
            return
        else:
            self.assertNotIn(url, self.remote)
        self.puts.append((mid, key))
        self.remote[url] = path.read_bytes()

    def test_routes_signature_revocation_version_and_expiry(self):
        key = self.keys["mirrors"]
        path = publish.sign_routes(self.site, self.root, key, self.config)[0]
        doc = env.load(path)
        verify = lambda d, root=self.root, **kw: env.verify(d, root, "mirrors", "mirrors", **kw)
        first = verify(doc)["version"]
        publish.sign_routes(self.site, self.root, key, self.config)
        self.assertGreater(verify(env.load(path), floor=first)["version"], first)
        with self.assertRaises(ValueError):
            verify(doc, floor=first)
        with self.assertRaises(ValueError):
            verify(doc, self.root | {"revoked_key_ids": ["mirrors"]})
        with self.assertRaises(ValueError):
            env.verify(doc, self.root, "mirrors", "nightly")
        with self.assertRaises(ValueError):
            env.sign("mirrors", doc["payload"], self.root, "mirrors", self.keys["nightly"][1])
        with (
            patch.object(env, "now", return_value=env.now() + timedelta(days=32)),
            self.assertRaises(ValueError),
        ):
            verify(doc)
        doc["payload"]["mirrors"]["cn-cnb"]["weight"] = 0
        with self.assertRaises(ValueError):
            verify(doc)

    def test_tree_chunks_and_paths(self):
        path = self.work / "a.tgz"
        path.write_bytes(archive({"top/a/x": b"hello"}))
        records = (
            b"D\x00a\x000555\x000\x00\nF\x00a/x\x000444\x005\x00" + sha(b"hello").encode() + b"\n"
        )
        self.assertEqual(objects.tree_hash(path, "top", True), sha(records))
        self.assertNotEqual(objects.tree_hash(path, "top"), sha(records))
        with self.assertRaises(ValueError):
            objects.tree_hash(path, "other")
        path.write_bytes(archive({"../escape": b"x"}))
        with self.assertRaises(ValueError):
            objects.tree_hash(path)
        first = b"a" * (8 * 1024**2)
        self.assertEqual(
            objects.hash_stream(io.BytesIO(first + b"x"))["chunk_sha256s"], [sha(first), sha(b"x")]
        )

    def test_ecc_runtime_version_paths_and_fallback(self):
        path = self.work / "ecc.tgz"
        metadata = "ecc/_internal/ecc-0.2.0a1.dist-info/METADATA"
        for prefix in ("", "bundle"):
            with self.subTest(prefix=prefix):
                member = (Path(prefix) / metadata).as_posix()
                path.write_bytes(archive({member: b"Name: ECC  \r\nVersion: 0.2.0a1  \r\n"}))
                self.assertEqual(snapshot.ecc_runtime_version(path, prefix), "0.2.0a1")

        path.write_bytes(
            archive(
                {
                    "_internal/ecc_tools_bin-1.dist-info/METADATA": b"Name: ecc-tools-bin\n",
                    "other/_internal/ecc-1.dist-info/METADATA": b"Name: ecc\nVersion: 1\n",
                }
            )
        )
        self.assertEqual(snapshot.ecc_runtime_version(path, fallback="legacy"), "legacy")
        with self.assertRaisesRegex(ValueError, "missing ECC runtime version metadata"):
            snapshot.ecc_runtime_version(path)

    def test_ecc_runtime_version_rejects_invalid_metadata_even_with_fallback(self):
        path = self.work / "ecc.tgz"
        member = "_internal/ecc-1.dist-info/METADATA"
        for headers in (
            b"",
            b"Version:   \n",
            b"Version: 1\r\n extra\r\n",
            b"Version: 1\nVersion: 2\n",
        ):
            with self.subTest(headers=headers):
                path.write_bytes(archive({member: b"Name: ecc\n" + headers}))
                with self.assertRaises(ValueError):
                    snapshot.ecc_runtime_version(path, fallback="legacy")

        data = b"Name: ecc\nVersion: 1\n\n"
        path.write_bytes(archive({member: data, "_internal/ecc-2.dist-info/METADATA": data}))
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            snapshot.ecc_runtime_version(path, fallback="legacy")
        path.write_bytes(archive({member: data + b"x" * 1024**2}))
        with self.assertRaisesRegex(ValueError, "oversized"):
            snapshot.ecc_runtime_version(path, fallback="legacy")
        with tarfile.open(path, "w:gz") as tar:
            link = tarfile.TarInfo(member)
            link.type = tarfile.SYMTYPE
            link.linkname = "elsewhere"
            tar.addfile(link)
        with self.assertRaisesRegex(ValueError, "non-regular"):
            snapshot.ecc_runtime_version(path, fallback="legacy")

    def test_freeze_retries_only_after_transfer(self):
        path = self.work / "tool.tar.gz"
        path.write_bytes(b"payload")
        entry = {"archive_name": path.name, **objects.hash_stream(io.BytesIO(b"payload"))}
        for mid, codes in (("global-github", [404, 404]), ("cn-oss", [522, 404])):
            with self.subTest(mid=mid):
                route = self.config["mirrors"][mid]
                key = objects.object_key(route, entry)
                url = f"{route['base_url']}/{key}"
                attempts = []

                def fetch(target, expected):
                    if target in self.remote:
                        attempts.append(target)
                        if len(attempts) <= len(codes):
                            raise HTTPError(target, codes[len(attempts) - 1], "pending", {}, None)
                    return self.fetch(target, expected)

                with (
                    patch.object(objects, "routes", return_value={mid: route}),
                    patch.object(objects, "transfer", side_effect=self.transfer) as transfer,
                    patch.object(objects, "fetch", side_effect=fetch) as get,
                    patch.object(objects, "sleep") as sleep,
                ):
                    frozen = objects.freeze(entry, self.config, path)
                    transfer.assert_called_once_with(mid, key, path)
                    self.assertEqual(get.call_count, 3)
                    self.assertEqual(attempts, [url] * 3)
                    self.assertEqual(sleep.call_args_list, [call(1), call(2)])
                    self.assertEqual(frozen["mirrors"], [{"mirror_id": mid, "url": url}])

                    del self.remote[url]
                    sleep.reset_mock()
                    get.reset_mock()
                    transfer.reset_mock()
                    with self.assertRaises(HTTPError) as error:
                        objects.freeze(entry, self.config)
                    self.assertEqual(error.exception.code, 404)
                    get.assert_called_once_with(url, entry)
                    sleep.assert_not_called()
                    transfer.assert_not_called()

    def test_freeze_transfers_before_readback(self):
        path = self.work / "tool.tar.gz"
        path.write_bytes(b"payload")
        entry = {"archive_name": path.name, **objects.hash_stream(io.BytesIO(b"payload"))}
        oss = self.config["mirrors"]["cn-oss"]
        github = self.config["mirrors"]["global-github"]
        oss_key = objects.object_key(oss, entry)
        github_key = objects.object_key(github, entry)
        oss_url = f"{oss['base_url']}/{oss_key}"
        github_url = f"{github['base_url']}/{github_key}"
        expected = [
            call.transfer("cn-oss", oss_key, path),
            call.fetch(oss_url, entry),
            call.transfer("global-github", github_key, path),
            call.fetch(github_url, entry),
        ]
        events = Mock()
        events.fetch.side_effect = self.fetch
        events.transfer.side_effect = self.transfer
        with (
            patch.object(objects, "fetch", events.fetch),
            patch.object(objects, "transfer", events.transfer),
            patch.object(objects, "sleep") as sleep,
        ):
            frozen = objects.freeze(entry, self.config, path)
            self.assertEqual(events.mock_calls, expected)
            events.reset_mock()
            self.assertEqual(objects.freeze(entry, self.config, None), frozen)
            self.assertEqual(
                events.mock_calls, [call.fetch(oss_url, entry), call.fetch(github_url, entry)]
            )
            for url, calls in ((oss_url, expected[:2]), (github_url, expected)):
                with self.subTest(url=url), patch.dict(self.remote, {url: b"corrupt"}):
                    events.reset_mock()
                    with self.assertRaisesRegex(ValueError, "archive_sha256 mismatch"):
                        objects.freeze(entry, self.config, path)
                    self.assertEqual(events.mock_calls, calls)
                    sleep.assert_not_called()
                    self.assertEqual(self.remote[url], b"corrupt")
                    self.assertEqual(
                        self.puts, [("cn-oss", oss_key), ("global-github", github_key)]
                    )

    def test_promote_transfers_before_snapshot_readback(self):
        key = "v1/snapshots/hash.json"
        path = self.site / key
        path.parent.mkdir(parents=True)
        path.write_bytes(b"{}")
        url = f"https://release.openecos.com/{key}"
        expected = objects.hash_stream(io.BytesIO(b"{}"))
        events = Mock()
        events.fetch.side_effect = self.fetch
        events.transfer.side_effect = self.transfer
        with (
            patch.object(publish, "transfer", events.transfer),
            patch.object(publish, "fetch", events.fetch),
            patch.object(objects, "sleep") as sleep,
        ):
            for _ in range(2):
                events.reset_mock()
                publish.promote(self.site, [path], self.config)
                self.assertEqual(
                    events.mock_calls,
                    [call.transfer("cn-oss", key, path), call.fetch(url, expected)],
                )
            events.reset_mock()
            events.fetch.side_effect = [
                HTTPError(url, 404, "pending", {}, None),
                HTTPError(url, 522, "timeout", {}, None),
                expected,
            ]
            publish.promote(self.site, [path], self.config)
            events.transfer.assert_called_once_with("cn-oss", key, path)
            self.assertEqual(events.fetch.call_args_list, [call(url, expected)] * 3)
            self.assertEqual(sleep.call_args_list, [call(1), call(2)])

            events.reset_mock()
            sleep.reset_mock()
            events.fetch.side_effect = self.fetch
            self.remote[url] = b"[]"
            with self.assertRaisesRegex(ValueError, "archive_sha256 mismatch"):
                publish.promote(self.site, [path], self.config)
            events.fetch.assert_called_once_with(url, expected)
            sleep.assert_not_called()
            self.assertEqual(self.puts, [("cn-oss", key)])

    def test_freeze_readback_and_regional_gate(self):
        self.assertIs(self.config["mirrors"]["cn-cnb"]["enabled"], False)
        self.assertEqual(objects.routes(self.config).keys(), {"cn-oss", "global-github"})
        path = self.work / "a.tar.gz"
        path.write_bytes(b"payload")
        entry = {
            "archive_name": path.name,
            "archive_sha256": sha(b"payload"),
            "size": 7,
            "strip_prefix": "top",
        }
        with (
            patch.object(objects, "fetch", self.fetch),
            patch.object(objects, "transfer", self.transfer),
        ):
            for field, value in (("size", 1), ("archive_sha256", "a" * 64)):
                with self.assertRaises(ValueError):
                    objects.freeze(entry | {field: value}, self.config, path)
            self.assertFalse(self.puts)
            frozen = objects.freeze(entry, self.config, path)
            self.assertEqual(len(self.puts), 2)
            self.assertEqual(objects.freeze(entry, self.config), frozen)
            for mirror in frozen["mirrors"]:
                url = mirror["url"]
                self.remote[url] = b"corrupt"
                with self.assertRaises(ValueError):
                    objects.freeze(entry, self.config, path)
                self.remote[url] = b"payload"
            self.config["mirrors"]["cn-cnb"]["enabled"] = True
            self.assertEqual(
                objects.routes(self.config).keys(), {"cn-cnb", "cn-oss", "global-github"}
            )
            self.assertEqual(len(objects.freeze(entry, self.config, path)["mirrors"]), 3)
            self.assertEqual(len(self.puts), 3)
            self.config["mirrors"]["cn-cnb"]["enabled"] = False
            self.config["mirrors"]["global-github"]["enabled"] = False
            with self.assertRaises(ValueError):
                objects.freeze(entry, self.config, path)
            self.config["mirrors"]["r2"] = {
                "base_url": "https://cdn.example",
                "region": "global",
                "weight": 50,
                "enabled": True,
            }
            self.config["regions"]["global"]["data_plane"].append("r2")
            self.assertEqual(
                objects.freeze(entry, self.config, path)["mirrors"][-1]["mirror_id"], "r2"
            )
            self.config["mirrors"]["cn-oss"]["enabled"] = False
            with self.assertRaises(ValueError):
                objects.routes(self.config)

    def test_quota_checks_both_backups_and_protects_shared(self):
        def obj(data):
            item = {"archive_name": "a.tgz", "archive_sha256": sha(data), "size": len(data)}
            with patch.object(objects, "fetch"):
                return objects.freeze(item, self.config)

        current = {"channel": "nightly", "components": {"a": obj(b"a")}}
        self.assertEqual(objects.prune([current], self.config, quota=0, keep=0), [])
        self.config["mirrors"]["cn-cnb"]["enabled"] = True
        a, b, c = obj(b"a"), obj(b"b"), obj(b"c")
        self.config["mirrors"]["cn-cnb"]["enabled"] = False
        snaps = [
            {"channel": "alpha", "components": {"c": c}},
            current,
            {"channel": "nightly", "components": {"a": a, "b": b, "c": c}},
        ]

        def prune():
            return objects.prune(snaps, self.config, quota=2, keep=1, apply=True)

        with (
            patch.object(objects, "transfer") as transfer,
            patch.object(objects, "fetch", self.fetch),
        ):
            for m in b["mirrors"]:
                with self.assertRaises(HTTPError):
                    prune()
                transfer.assert_not_called()
                self.remote[m["url"]] = b"b"
            self.assertEqual(len(prune()), 1)
            transfer.assert_called_once()
            self.assertIn(sha(b"b"), transfer.call_args.args[1])

    def test_prune_without_cnb_or_with_disabled_backup(self):
        self.config["regions"]["cn"]["data_plane"].remove("cn-cnb")
        cnb = self.config["mirrors"].pop("cn-cnb")
        self.assertEqual(objects.prune([], self.config), [])
        self.config["mirrors"]["cn-cnb"] = cnb
        obj = {"archive_name": "a.tgz", "archive_sha256": sha(b"a"), "size": 1}
        obj["mirrors"] = [
            {"mirror_id": mid, "url": mirror["base_url"] + "/" + objects.object_key(mirror, obj)}
            for mid, mirror in self.config["mirrors"].items()
        ]
        self.config["mirrors"]["global-github"]["enabled"] = False
        self.config["regions"]["global"]["data_plane"].append("global-gh-pages")
        snaps = [{"channel": "nightly", "components": {"a": obj}}]
        with patch.object(objects, "fetch"), patch.object(objects, "transfer") as transfer:
            with self.assertRaisesRegex(ValueError, "inactive historical backup"):
                objects.prune(snaps, self.config, quota=0, keep=0, apply=True)
            transfer.assert_not_called()

    def test_pdk_fixture_9t_and_per_source_hashes(self):
        fixture = runpy.run_path(str(NIX / "tests/pdk_fixtures.py"))
        rules = tomllib.loads((NIX / "toolchain.toml").read_text())
        self.assertEqual(list(fixture["CELL_LEFS"]), rules["pdk"]["cell_lefs"])
        self.assertEqual(list(fixture["liberty_paths"]()), rules["pdk"]["liberty_files"])
        assets = fixture["build_release_assets"]()
        routes = fixture["default_routes"](assets)
        name = fixture["BASE_ASSET"]
        gh, cn = (routes[f"/{mid}/{name}"]["data"] for mid in ("github", "cnb"))
        self.assertNotEqual(sha(gh), sha(cn))
        with tarfile.open(fileobj=io.BytesIO(cn)) as tar:
            self.assertEqual(tar.extractfile("VERSION").read(), b"ics55-v2\n")
            files = pdk.checksums(tar.extractfile("release-files.sha256").read())
            self.assertEqual(len(files), 53)
            self.assertEqual(sum(pdk.layer(f) == "nldm-sta" for f in files), 6)
        self.assertEqual(sum(bool(a.dest) for a in assets.values()), 7)

    def pdk_registry(self, split=False, edit_ccs=None, base_members=None):
        rules = tomllib.loads((NIX / "toolchain.toml").read_text())
        packages, files, archives = [], {}, {}
        ccs_files, ccs_archives = {}, {}
        commit = "b" * 40
        base = "https://upstream.example/"
        for pkg in rules["pdk_pkg"][1:]:
            name = pkg["id"] + ".tar.bz2"
            dest = pkg["dest"]
            vt = dest.split("_")[-1]
            if pkg["kind"] == "gds":
                names = (
                    ["gds/io.gds", "gds/pad.gds"]
                    if dest == "IP/IO"
                    else [f"gds/ICsprout55_9T{vt}_basic.gds"]
                )
            else:
                corners = {
                    f"{pv}_{t}c"
                    for pv in ("ss_v0p9", "ss_v1p08", "ff_v1p1", "ff_v1p32")
                    for t in (-40, 125, 85)
                } | {f"tt_v{v}_{t}c" for v in ("1p0", "1p2") for t in (25, 85)}
                names = [f"liberty/ICsprout55_9T{vt}_{c}_basic_nldm.lib" for c in sorted(corners)]
                for speed in ("ss", "ff", "tt"):
                    ccs = {
                        n.replace("_nldm.lib", "_ccs.lib"): n.encode()
                        for n in names
                        if f"_{speed}_" in n
                    }
                    ccs_files.update({f"{dest}/{n}": v for n, v in ccs.items()})
                    if edit_ccs and vt == "HVT" and speed == "ff":
                        edit_ccs(ccs)
                    ccs_archives[name.replace("nldm", "ccs_" + speed)] = archive(ccs, "w:bz2")
            content = {n: n.encode() for n in names}
            files.update({f"{dest}/{n}": v for n, v in content.items()})
            data = archives[name] = archive(content, "w:bz2")
            packages.append(
                {
                    "path": name,
                    "dest": dest,
                    "url": base + name,
                    "sha256": sha(data),
                    "size": len(data),
                }
            )
        self.remote.update({base + k: v for k, v in (archives | ccs_archives).items()})
        if split:
            manifests = {
                "root/sha256/release-assets.sha256": checksums(archives),
                "root/sha256/release-files.sha256": checksums(files),
                "root/sha256/release-ccs-lib-archives.sha256": checksums(ccs_archives),
                "root/sha256/release-ccs-lib-files.sha256": checksums(ccs_files),
            }
        else:
            manifests = {
                "root/release-assets.sha256": checksums(archives | ccs_archives),
                "root/release-files.sha256": checksums(files | ccs_files),
            }
        src = archive({"root/VERSION": b"ics55-v2", **manifests, **(base_members or {})})
        self.remote[base + "base"] = src
        lock = {
            "url": base + "base",
            "sha256": sha(src),
            "size": len(src),
            "strip_prefix": "root",
            "packages": packages,
        }
        return [{"versions": [{"version": commit, "platforms": {"all-platform": lock}}]}]

    def test_split_pdk_build(self):
        registry = {"pdks": self.pdk_registry(split=True)}
        emitted = {}
        large = [f"ccs-{vt}-{speed}" for vt in ("hvt", "lvt", "svt") for speed in ("ff", "ss")]
        medium = [f"ccs-{vt}-tt" for vt in ("hvt", "lvt", "svt")]
        layers = sorted(large + medium + ["gds", "nldm-core", "nldm-sta", "nldm-extra"])
        first_four = {f"input-{name}.tar.bz2" for name in large[:4]}
        started = Mock()
        barrier = threading.Barrier(4, action=started, timeout=10)

        def fetch(url, expected, output):
            if output.name in first_four:
                barrier.wait()
            return self.fetch(url, expected, output)

        def emit(cid, path, prefix, *_):
            self.assertIs(threading.current_thread(), threading.main_thread())
            self.assertNotIn(cid, emitted)
            emitted[cid] = path

        with patch.object(pdk.os, "cpu_count", return_value=4), patch.object(pdk, "fetch", fetch):
            pdk.build(registry, self.work, emit)
        started.assert_called_once()
        self.assertEqual(list(emitted), [pdk.BASE] + [pdk.PREFIX + name for name in layers])
        self.assertEqual(list(self.work.glob("input-*.tar.bz2")), [])
        base = emitted.pop(pdk.BASE)
        lock = registry["pdks"][0]["versions"][0]["platforms"]["all-platform"]
        self.assertEqual(sha(base.read_bytes()), lock["sha256"])
        self.assertEqual(list(self.work.glob("raw-icsprout55-pdk-*.tar.gz")), [])
        assets, files = pdk.base_files(base, "root")
        self.assertEqual((len(assets), sum("_ccs_" in n for n in assets)), (16, 9))
        self.assertEqual((len(files), sum(n.endswith("_ccs.lib") for n in files)), (101, 48))
        seen = {}
        for cid, path in emitted.items():
            if path.suffix == ".bz2":
                self.assertEqual(path.read_bytes()[:4], b"BZh1")
            with tarfile.open(path) as tar:
                for member in tar:
                    self.assertEqual(cid, pdk.PREFIX + pdk.layer(member.name))
                    self.assertNotIn(member.name, seen)
                    seen[member.name] = sha(tar.extractfile(member).read())
        self.assertEqual(seen, files)

        parallel = {cid: path.read_bytes() for cid, path in emitted.items()}
        emitted.clear()
        with (
            patch.object(pdk.os, "cpu_count", return_value=1),
            patch.object(pdk, "fetch", wraps=self.fetch) as get,
        ):
            pdk.build(registry, self.work, emit)
        tasks = large + ["legacy"] * 7 + medium
        self.assertEqual(
            [c.args[2].name for c in get.call_args_list[1:]],
            [f"input-{name}.tar.bz2" for name in tasks],
        )
        emitted.pop(pdk.BASE)
        self.assertEqual({cid: path.read_bytes() for cid, path in emitted.items()}, parallel)

    def test_pdk_build_strips_community_deterministically(self):
        community = tarfile.TarInfo("root/community")
        community.type = tarfile.DIRTYPE
        script = tarfile.TarInfo("root/bin/setup.sh")
        script.mode = 0o755
        script.mtime = 12345
        allowed = {
            "root/IP/IO/liberty/io.lib": b"io",
            "root/model/hspice/m.lib": b"hspice",
            "root/model/spectre/s.lib": b"spectre",
        }
        members = {
            community: b"",
            "root/community/pr-58/IP/STD_cell/filldens/filldens.gds": b"gds",
            "root/community/pr-58/model/ngspice/foo.lib": b"lib",
            "root/community/pr-58/README": b"optional",
            **allowed,
            script: b"#!/bin/sh\n",
        }
        registry = {"pdks": self.pdk_registry(split=True, base_members=members)}
        emitted = {}

        def emit(cid, path, *_):
            emitted[cid] = path

        with patch.object(pdk, "fetch", self.fetch):
            pdk.build(registry, self.work, emit)
            base = emitted[pdk.BASE]
            first = base.read_bytes()
            self.assertEqual(list(self.work.glob("raw-icsprout55-pdk-*.tar.gz")), [])
            pdk.base_files(base, "root")
            objects.tree_info(base, "root", readonly=True)
            with tarfile.open(base) as tar:
                for name in tar.getnames():
                    self.assertNotEqual(name, "root/community")
                    self.assertFalse(name.startswith("root/community/"))
                for name, data in allowed.items():
                    self.assertEqual(tar.extractfile(name).read(), data)
                self.assertEqual(tar.getmember(script.name).mode, 0o755)
                self.assertEqual(tar.getmember(script.name).mtime, 0)
            emitted.clear()
            pdk.build(registry, self.work, emit)
            self.assertEqual(emitted[pdk.BASE].read_bytes(), first)

    def test_pdk_rejects_invalid_base_payload_before_package_download(self):
        def hardlink(name, target):
            link = tarfile.TarInfo(f"root/{name}")
            link.type = tarfile.LNKTYPE
            link.linkname = f"root/{target}"
            return {link: b""}

        unlisted = "unlisted PDK base payload"
        mismatch = "PDK base file SHA mismatch"
        for members, error in (
            ({"root/IP/STD_cell/filldens.gds": b"unlisted"}, unlisted),
            ({"root/model/ngspice/foo.lib": b"unlisted"}, unlisted),
            ({"root/IP/IO/liberty/io.gds": b"unlisted"}, unlisted),
            ({"root/IP/IO/gds/io.gds": b"wrong"}, mismatch),
            (hardlink("IP/IO/gds/extra.gds", "VERSION"), unlisted),
            (hardlink("IP/IO/gds/io.gds", "VERSION"), mismatch),
            (hardlink("bin/link", "missing"), "invalid PDK base hardlink"),
        ):
            with self.subTest(members=members), patch.object(pdk, "fetch", wraps=self.fetch) as get:
                registry = {"pdks": self.pdk_registry(split=True, base_members=members)}
                base = registry["pdks"][0]["versions"][0]["platforms"]["all-platform"]
                emit = Mock()
                with self.assertRaisesRegex(ValueError, error):
                    pdk.build(registry, self.work, emit)
                self.assertEqual([c.args[0] for c in get.call_args_list], [base["url"]])
                emit.assert_not_called()
                self.assertEqual(list(self.work.glob("raw-icsprout55-pdk-*.tar.gz")), [])

    def test_pdk_base_rejects_links_into_community(self):
        src = self.work / "raw.tar.gz"
        dst = self.work / "base.tar.gz"
        for kind, link_type, target in (
            ("symlink", tarfile.SYMTYPE, "../community/file"),
            ("hardlink", tarfile.LNKTYPE, "root/community/file"),
        ):
            with self.subTest(kind=kind):
                link = tarfile.TarInfo("root/bin/link")
                link.type = link_type
                link.linkname = target
                src.write_bytes(archive({"root/community/file": b"optional", link: b""}))
                with self.assertRaisesRegex(ValueError, f"PDK base {kind} targets community"):
                    pdk.prepare_base(src, "root", {}, dst)
                self.assertFalse(dst.exists())

    def test_pdk_rejects_bad_ccs_members_and_cleans_inputs(self):
        def tamper(ccs):
            ccs[next(iter(ccs))] = b"tampered"

        def wrong_layer(ccs):
            name = "liberty/ICsprout55_9THVT_ss_v1p08_125c_basic_ccs.lib"
            ccs[name] = name.replace("_ccs.lib", "_nldm.lib").encode()

        for edit, error in (
            (tamper, "PDK file SHA mismatch"),
            (dict.popitem, "incomplete PDK release-files coverage"),
            (wrong_layer, "unexpected PDK layer ccs-hvt-ss"),
        ):
            with self.subTest(error=error), patch.object(pdk, "fetch", self.fetch):
                registry = {"pdks": self.pdk_registry(split=True, edit_ccs=edit)}
                emit = Mock()
                with self.assertRaisesRegex(ValueError, error):
                    pdk.build(registry, self.work, emit)
                self.assertEqual([c.args[0] for c in emit.call_args_list], [pdk.BASE])
                self.assertEqual(list(self.work.glob("input-*.tar.bz2")), [])

    def test_pdk_validates_all_locks_before_package_download(self):
        registry = {"pdks": self.pdk_registry()}
        base = registry["pdks"][0]["versions"][0]["platforms"]["all-platform"]
        max(base["packages"], key=lambda pkg: pkg["path"])["sha256"] = "0" * 64
        with (
            patch.object(pdk, "fetch", wraps=self.fetch) as get,
            self.assertRaisesRegex(ValueError, "wrong PDK package lock"),
        ):
            pdk.build(registry, self.work, Mock())
        self.assertEqual([c.args[0] for c in get.call_args_list], [base["url"]])

    def test_invalid_split_pdk_manifests(self):
        path = self.work / "base.tar.gz"
        manifests = {
            "root/VERSION": b"ics55-v2",
            "root/sha256/release-assets.sha256": checksums({"base.tar": b"a"}),
            "root/sha256/release-files.sha256": checksums({"base.lib": b"b"}),
            "root/sha256/release-ccs-lib-archives.sha256": checksums({"ccs.tar": b"c"}),
            "root/sha256/release-ccs-lib-files.sha256": checksums({"ccs.lib": b"d"}),
        }
        for kind, ccs_kind in (("assets", "archives"), ("files", "files")):
            base = f"release-{kind}.sha256"
            ccs = f"root/sha256/release-ccs-lib-{ccs_kind}.sha256"
            data = manifests[f"root/sha256/{base}"]
            for error, members in (
                ("ambiguous", manifests | {f"root/{base}": data}),
                ("missing", {k: v for k, v in manifests.items() if k != ccs}),
                ("duplicate", manifests | {ccs: manifests[ccs] + data}),
            ):
                with self.subTest(kind=kind, error=error):
                    path.write_bytes(archive(members))
                    with self.assertRaisesRegex(ValueError, error):
                        pdk.base_files(path, "root")

    def inputs(self):
        tools = {}
        for cid, pattern in snapshot.PATTERNS.items():
            name = pattern.replace("*", cid)
            root = "" if cid == "ecc" else "root/"
            data = archive({root + "binary": cid.encode()})
            (self.assets / name).write_bytes(data)
            (self.assets / (name + ".sha256")).write_text(sha(data))
            tools[cid] = {"commit": "a" * 40, "version": "1.0", "fresh": True}
        tools["pdk"] = {"commit": "b" * 40, "version": "b" * 40, "fresh": True}
        registry = {"pdks": self.pdk_registry(), "tools": []}
        for cid in snapshot.BACKEND + snapshot.FRONTEND + snapshot.AGENT:
            url = "https://upstream.example/" + cid + ".tgz"
            data = self.remote[url] = archive({cid: b"x"})
            entry = {"url": url, "sha256": sha(data), "size": len(data)}
            if cid == "yosys":
                oss = {"date": "2026-10-14", "sha256": sha(data)}
            version = "0.1.0" if cid == "ecos-agent" else "1.0"
            registry["tools"].append(
                {
                    "name": cid,
                    "versions": [{"version": version, "platforms": {"linux-x86_64": entry}}],
                }
            )
        licenses = {
            cid: "Apache-2.0"
            for cid in set(tools) | set(snapshot.BACKEND + snapshot.FRONTEND + snapshot.AGENT)
        }
        licenses["ecc-placeopt"] = "GPL-3.0-or-later"
        plan = {"tag": "v0.1.0-nightly.20261215", "tools": tools, "oss": oss}
        return registry, plan, licenses

    def slim_inputs(self):
        registry, plan, licenses = self.inputs()
        # A tiny suite exercises both helper scripts with a real dependency-free ELF
        # and deterministic stand-ins for the Yosys smoke-test commands.
        root = self.work / "oss-cad-suite"
        for folder in ("bin", "libexec", "lib/tcl8.6", "share/yosys/plugins"):
            (root / folder).mkdir(parents=True)
        plugin = root / "share/yosys/plugins/slang.so"
        subprocess.run(
            ["gcc", "-shared", "-nostdlib", "-x", "c", "-", "-o", plugin],
            input=b"int stub;",
            check=True,
        )
        (root / "libexec/tool").write_bytes(plugin.read_bytes())
        (root / "lib/tcl8.6/init.tcl").write_text("test")
        (root / "unused").write_text("not part of the slim archive")
        for tool in ("yosys", "yosys-abc"):
            (root / "bin" / tool).write_text(
                "#!/bin/sh\n# /libexec/tool\necho 'ABC RESULTS:'\necho stub > mapped.v\n"
            )
        source = self.work / "suite.tgz"
        with tarfile.open(source, "w:gz") as tar:
            tar.add(root, arcname=root.name)
        data = source.read_bytes()
        url = "https://upstream.example/yosys.tgz"
        self.remote[url] = data
        yosys = next(tool for tool in registry["tools"] if tool["name"] == "yosys")
        yosys["versions"][0]["platforms"]["linux-x86_64"].update(
            sha256=sha(data), size=len(data), strip_prefix=root.name
        )
        plan["oss"]["sha256"] = sha(data)
        for name, value in (("registry", registry), ("release", plan), ("licenses", licenses)):
            env.write(self.assets / f"{name}.json", value)
        publish.sign_routes(self.site, self.root, self.keys["mirrors"], self.config)
        for module in (objects, snapshot, pdk):
            self.enterContext(patch.object(module, "fetch", self.fetch))
        self.enterContext(patch.object(objects, "transfer", self.transfer))
        return source, plan

    def publish_fixture(self, channel="nightly", **options):
        def gate(candidate, snap, report):
            env.write(report / "result.json", {"snapshot_digest": env.digest(snap)})

        with patch.object(publish, "combination", gate):
            return publish.publish(
                channel,
                self.site,
                self.root,
                self.keys["stable" if channel == "alpha" else channel],
                self.assets,
                self.work,
                self.config,
                self.work / "report",
                **options,
            )

    def test_slim_build_signed_snapshot_and_mirrors(self):
        source, plan = self.slim_inputs()
        self.publish_fixture(build_slim_yosys=True)
        _, snap = env.read_channel(self.site, "nightly", self.root)
        component = snap["components"]["yosys"]
        upstream = "https://upstream.example/yosys.tgz"
        self.assertEqual(
            snap["provenance"]["yosys"],
            {
                "source_archive_sha256": sha(source.read_bytes()),
                "source_url": upstream,
                "source_version": plan["oss"]["date"],
            },
        )
        (archive,) = self.work.glob("*/build/slim-yosys.tar.gz")
        data = archive.read_bytes()
        self.assertEqual(component["archive_name"], archive.name)
        self.assertEqual(component["strip_prefix"], "")
        self.assertEqual(component["size"], len(data))
        self.assertEqual(component["archive_sha256"], sha(data))
        self.assertEqual(component["chunk_size"], objects.CHUNK)
        self.assertEqual(component["chunk_sha256s"], [sha(data)])
        self.assertEqual(
            component["tree_sha256"],
            env.load(archive.parent / "provenance.json")["component"]["tree_sha256"],
        )
        with tarfile.open(archive) as tar:
            self.assertNotIn("unused", tar.getnames())
            self.assertEqual(component["unpacked_size"], sum(m.size for m in tar if m.isfile()))
        self.assertEqual(len(component["mirrors"]), 2)
        for mirror in component["mirrors"]:
            self.assertTrue(mirror["url"].endswith(sha(data) + "/" + archive.name))
            self.assertEqual(self.remote[mirror["url"]], data)
        self.assertFalse(any(plan["oss"]["sha256"] in key for _, key in self.puts))
        self.puts.clear()
        del self.remote[upstream]
        self.assertEqual(self.publish_fixture(slim_yosys=archive), [])
        self.assertFalse(self.puts)

    def test_slim_rejects_unverified_or_tampered_input_before_upload(self):
        source, plan = self.slim_inputs()
        out = self.work / "prebuilt"
        subprocess.run(
            [
                sys.executable,
                snapshot.SLIM_TOOLS / "build_slim_yosys.py",
                source,
                out,
                "--sha256",
                plan["oss"]["sha256"],
            ],
            check=True,
        )
        archive = out / "slim-yosys.tar.gz"
        receipt = out / "provenance.json"
        original = env.load(receipt)
        receipt.unlink()
        with self.assertRaises(FileNotFoundError):
            self.publish_fixture(slim_yosys=archive)
        env.write(receipt, original | {"source_archive_sha256": "0" * 64})
        with self.assertRaisesRegex(ValueError, "suite lock"):
            self.publish_fixture(slim_yosys=archive)
        env.write(
            receipt, original | {"component": original["component"] | {"tree_sha256": "0" * 64}}
        )
        with self.assertRaisesRegex(ValueError, "tree mismatch"):
            self.publish_fixture(slim_yosys=archive)
        env.write(receipt, original)
        with patch.object(
            subprocess, "run", side_effect=subprocess.CalledProcessError(1, "verify")
        ) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                self.publish_fixture(slim_yosys=archive)
            self.assertEqual(run.call_args.args[0][1].name, "verify_slim_yosys.py")
        archive.write_bytes(archive.read_bytes() + b"tamper")
        with self.assertRaisesRegex(ValueError, "archive identity"):
            self.publish_fixture(slim_yosys=archive)
        self.assertFalse(self.puts)
        self.assertFalse((self.site / "v1/channels").exists())
        self.assertFalse((self.site / "v1/snapshots").exists())

    def alpha_inputs(self):
        source, plan = self.slim_inputs()
        alpha = {
            "tag": "v1.0.0-alpha.1",
            "tools": {"ecc": {"commit": "a" * 40, "version": "1.0.0-alpha.1"}},
            "oss": plan["oss"],
        }
        self.enterContext(patch.object(publish, "alpha_plan", return_value=alpha))
        return source

    def test_slim_cannot_replace_published_full_suite(self):
        self.alpha_inputs()
        self.publish_fixture("alpha")
        old = env.read_channel(self.site, "alpha", self.root)
        self.puts.clear()
        with self.assertRaisesRegex(ValueError, "release tag already bound"):
            self.publish_fixture("alpha", build_slim_yosys=True)
        self.assertEqual(old, env.read_channel(self.site, "alpha", self.root))
        self.assertFalse(self.puts)

    def test_slim_cannot_rebind_alpha(self):
        source = self.alpha_inputs()
        self.publish_fixture("alpha", build_slim_yosys=source)
        old = env.read_channel(self.site, "alpha", self.root)
        self.puts.clear()
        (archive,) = self.work.glob("*/build/slim-yosys.tar.gz")
        self.assertEqual(self.publish_fixture("alpha", slim_yosys=archive), [])
        renamed = archive.rename(archive.with_name("different.tar.gz"))
        with self.assertRaisesRegex(ValueError, "release tag already bound"):
            self.publish_fixture("alpha", slim_yosys=renamed)
        self.assertEqual(old, env.read_channel(self.site, "alpha", self.root))
        self.assertFalse(self.puts)

    def compose_fixture(self, channel, registry, plan, licenses, previous=None):
        with (
            patch.object(objects, "transfer", self.transfer),
            patch.object(objects, "fetch", self.fetch),
            patch.object(snapshot, "fetch", self.fetch),
            patch.object(pdk, "fetch", self.fetch),
        ):
            return snapshot.compose(
                channel,
                registry,
                plan,
                previous or {},
                self.assets,
                self.work,
                self.config,
                licenses,
            )

    def test_alpha_ecc_runtime_version_preserves_release_label(self):
        registry, nightly, licenses = self.inputs()
        label = "0.2.0-alpha.1"
        plan = {
            "tag": "v" + label,
            "tools": {"ecc": {"commit": "a" * 40, "version": label}},
            "oss": nightly["oss"],
        }
        ecc = next(tool for tool in registry["tools"] if tool["name"] == "ecc")["versions"][0]
        ecc["version"] = label
        lock = ecc["platforms"]["linux-x86_64"]
        distributions = [("ecc_placeopt", "1"), ("ecc", "0.2.0a1"), ("ecc_tools_bin", "2")]
        data = archive(
            {
                f"./_internal/{name}-{version}.dist-info/METADATA": (
                    f"Name: {name}\nVersion: {version}\n".encode()
                )
                for name, version in distributions
            }
        )
        self.remote[lock["url"]] = data
        lock.update(sha256=sha(data), size=len(data))
        snap = self.compose_fixture("alpha", registry, plan, licenses)
        self.assertEqual(plan["tag"], "v0.2.0-alpha.1")
        self.assertEqual(plan["tools"]["ecc"]["version"], label)
        self.assertEqual(snap["release_tag"], "v0.2.0-alpha.1")
        self.assertEqual(snap["provenance"]["tools"]["ecc"]["version"], label)
        self.assertEqual(snap["components"]["ecc"]["version"], "0.2.0a1")
        self.assertEqual(snap["compatibility"]["ecc_version"], "0.2.0a1")

        # Older snapshots used the registry label for the very same archive.
        snap["components"]["ecc"]["version"] = label
        snap["compatibility"]["ecc_version"] = label
        rebuilt = self.compose_fixture("alpha", registry, plan, licenses, snap)
        self.assertEqual(rebuilt["compatibility"]["ecc_version"], "0.2.0a1")

    def test_alpha_post_release_tags_and_rejection(self):
        registry, nightly, licenses = self.inputs()
        placeopt = next(t for t in registry["tools"] if t["name"] == "ecc-placeopt")["versions"][0]
        placeopt["version"] = "0.2.0-alpha.2.1"
        ecc = next(t for t in registry["tools"] if t["name"] == "ecc")["versions"][0]
        lock = ecc["platforms"]["linux-x86_64"]

        for label, runtime in (
            ("0.2.0-alpha.2.post1", "0.2.0a2.post1"),
            ("0.2.0-alpha.2.post12", "0.2.0a2.post12"),
        ):
            with self.subTest(label=label):
                tag = "v" + label
                ecc["version"] = label
                data = archive(
                    {
                        f"./_internal/ecc-{runtime}.dist-info/METADATA": (
                            f"Name: ecc\nVersion: {runtime}\n".encode()
                        )
                    }
                )
                self.remote[lock["url"]] = data
                lock.update(sha256=sha(data), size=len(data))
                plan = {
                    "tag": tag,
                    "tools": {"ecc": {"commit": "a" * 40, "version": label}},
                    "oss": nightly["oss"],
                }
                snap = self.compose_fixture("alpha", registry, plan, licenses)
                self.assertEqual(snap["release_tag"], tag)
                self.assertEqual(snap["provenance"]["tools"]["ecc"]["version"], label)
                self.assertEqual(snap["compatibility"]["ecc_version"], runtime)
                self.assertEqual(snap["components"]["ecc-placeopt"]["version"], "0.2.0-alpha.2.1")

        # Verify channel publication accepts a post-release pointer cleanly.
        publish.point(self.site, snap, {}, self.root, self.keys["stable"])
        pointer, loaded = env.read_channel(self.site, "alpha", self.root)
        self.assertEqual(pointer["latest"]["tag"], "v0.2.0-alpha.2.post12")
        self.assertEqual(loaded["release_tag"], "v0.2.0-alpha.2.post12")

        for bad_tag in (
            "v0.2.0-alpha.2.post0",
            "v0.2.0-alpha.2.post01",
            "v0.2.0-alpha.2.post",
            "v0.2.0-alpha.2.post1\uff12",
            "v0.2.0-alpha.2.foo",
            "v0.2.0-alpha.2.1",
            "v0.2.0-alpha.2-post1",
            "v0.2.0",
            "v0.2.0-nightly.20261231",
            "0.2.0-alpha.2.post1",
        ):
            with self.subTest(bad_tag=bad_tag):
                plan = {
                    "tag": bad_tag,
                    "tools": {"ecc": {"commit": "a" * 40, "version": bad_tag.removeprefix("v")}},
                    "oss": nightly["oss"],
                }
                with self.assertRaisesRegex(ValueError, "wrong tag for channel"):
                    self.compose_fixture("alpha", registry, plan, licenses)

    def test_nightly_ecc_runtime_version_prefers_ci_then_metadata(self):
        registry, plan, licenses = self.inputs()
        path = self.assets / snapshot.PATTERNS["ecc"]
        data = archive({"_internal/ecc-1.dev1.dist-info/METADATA": b"Name: ecc\nVersion: 1.dev1\n"})
        path.write_bytes(data)
        Path(str(path) + ".sha256").write_text(sha(data))
        for expected in ("1.dev1", "1.dev2"):
            with self.subTest(expected=expected):
                if expected == "1.dev2":
                    (self.assets / "ecc.runtime-version").write_text("1.dev2\n")
                snap = self.compose_fixture("nightly", registry, plan, licenses)
                self.assertEqual(snap["components"]["ecc"]["version"], expected)
                self.assertEqual(snap["compatibility"]["ecc_version"], expected)
                self.assertEqual(snap["provenance"]["tools"]["ecc"]["version"], "1.0")

    def test_incremental_history_compat_and_alpha(self):
        registry, plan, licenses = self.inputs()

        def build(old):
            return snapshot.compose(
                "nightly", registry, plan, old, self.assets, self.work, self.config, licenses
            )

        key = self.keys["nightly"]
        with (
            patch.object(objects, "transfer", self.transfer),
            patch.object(objects, "fetch", self.fetch),
            patch.object(snapshot, "fetch", self.fetch),
            patch.object(pdk, "fetch", self.fetch),
        ):
            snap = build({})
            backend = ["ecc", "yosys", "ecc-placeopt", "kepler-formal", "pdk:ics55-9t-standard"]
            self.assertEqual(
                snap["suites"],
                {
                    "ecc_only": ["ecc"],
                    "backend_default": backend,
                    "studio_agent": backend + ["ecc-fe", "slang", "verilator", "ecos-agent"],
                    "frontend_cpu_sim": [
                        "ecc-fe-cpu-rtl",
                        "ecc-fe-soc-ysyx-am",
                        "ecc-fe-difftest-ref",
                        "ecc-fe-examples",
                        "riscv-toolchain",
                    ],
                    "frontend": snapshot.FRONTEND,
                },
            )
            self.assertEqual(snap["compatibility"]["workspace_schema_version"], 3)
            self.assertEqual(snap["compatibility"]["ecos_agent_contract_major"], 1)
            self.assertEqual(snap["compatibility"]["ecos_agent_version"], "0.1.0")
            self.assertEqual(snap["components"]["ecos-agent"]["version"], "0.1.0")
            self.assertEqual(len(snap["pdk_profiles"]), 4)
            self.assertEqual(len(snap["pdk_profiles"]["ics55-9t-ccs"]), 9)
            publish.point(self.site, snap, {}, self.root, key)
            old, prior = env.read_channel(self.site, "nightly", self.root)
            agent = self.remote.pop("https://upstream.example/ecos-agent.tgz")
            self.puts.clear()
            for tool in plan["tools"].values():
                tool["fresh"] = False
            self.assertIsNone(build(prior))
            self.assertFalse(self.puts)
            name = "ecc-cli-linux-x86_64.tar.gz"
            data = archive({"binary": b"changed"})
            (self.assets / name).write_bytes(data)
            (self.assets / (name + ".sha256")).write_text(sha(data))
            plan["tools"]["ecc"].update(fresh=True, commit="c" * 40)
            plan["tag"] += ".2"
            updated = build(prior)
            self.assertEqual(len(self.puts), 2)
            for cid, obj in prior["components"].items():
                if cid != "ecc":
                    self.assertEqual(updated["components"][cid], obj)
            publish.point(self.site, updated, old, self.root, key)
            latest, _ = env.read_channel(self.site, "nightly", self.root)
            self.assertGreater(latest["version"], old["version"])
            self.assertEqual(
                latest["history"],
                [{k: old["latest"][k] for k in ("tag", "snapshot_digest", "snapshot_path")}],
            )
            self.assertEqual(env.load(self.site / old["latest"]["snapshot_path"])["payload"], prior)
            compat = env.load(self.site / "v1/compat/nightly-releases.json")
            self.assertEqual(compat[0]["tag_name"], plan["tag"])
            self.assertIn("ecc-commit: " + "c" * 40, compat[0]["body"])
            self.assertIn("ecc-commit: " + "a" * 40, compat[1]["body"])
            plan["tools"]["pdk"]["commit"] = "d" * 40
            with self.assertRaises(ValueError):
                build(prior)
            self.remote["https://upstream.example/ecos-agent.tgz"] = agent
            alpha = snapshot.compose(
                "alpha",
                registry,
                {
                    "tag": "v1.0.0-alpha.1",
                    "tools": {"ecc": plan["tools"]["ecc"] | {"version": "1.0.0-alpha.1"}},
                    "oss": plan["oss"],
                },
                {},
                self.assets,
                self.work,
                self.config,
                licenses,
            )
            self.assertEqual(alpha["suites"], snap["suites"])
            with self.assertRaises(ValueError):
                publish.point(self.site, alpha, {}, self.root, key)
            publish.point(self.site, alpha, {}, self.root, self.keys["stable"])
            self.assertEqual(
                env.read_channel(self.site, "alpha", self.root),
                env.read_channel(self.site, "stable", self.root),
            )
            with self.assertRaises(ValueError):
                publish.point(self.site, updated, latest, self.root, key)

    def test_latest_probes_origin_before_fetching_frozen_bytes(self):
        path = self.work / "ecc-fe-latest.tar.gz"
        lock = {"url": "https://example.com/latest", "sha256": sha(b"old")}
        expected = {"archive_sha256": lock["sha256"], "size": 3}
        upstream = lock["url"]
        base = self.config["mirrors"]["cn-oss"]["base_url"].rstrip("/")
        key = f"{lock['sha256']}/{path.name}"
        v1_key = f"v1/objects/sha256/{key}"
        legacy = f"{base}/tools/assets/{key}"
        frozen = f"{base}/{v1_key}"

        def fetch(url, expected, output):
            if isinstance(self.remote.get(url), Exception):
                raise self.remote[url]
            return self.fetch(url, expected, output)

        def check_fetch(present, remote, order, error=None):
            self.remote = remote
            with (
                self.subTest(present=present, remote=remote),
                patch.object(snapshot, "exists", return_value=present) as probe,
                patch.object(snapshot, "fetch", wraps=fetch) as get,
            ):
                if error is None:
                    snapshot.fetch_locked(lock, expected, path, self.config)
                    self.assertEqual(path.read_bytes(), b"old")
                elif error is ValueError:
                    with self.assertRaisesRegex(ValueError, "archive_sha256 mismatch"):
                        snapshot.fetch_locked(lock, expected, path, self.config)
                else:
                    with self.assertRaises(type(error)) as raised:
                        snapshot.fetch_locked(lock, expected, path, self.config)
                    self.assertIs(raised.exception, error)
                probe.assert_called_once_with("cn-oss", v1_key)
                self.assertEqual(get.call_args_list, [call(url, expected, path) for url in order])

        check_fetch(False, {legacy: b"old"}, [legacy])
        check_fetch(False, {upstream: b"old"}, [legacy, upstream])
        check_fetch(True, {frozen: b"bad", upstream: b"old"}, [frozen], ValueError)
        check_fetch(False, {legacy: b"bad", upstream: b"old"}, [legacy], ValueError)
        unavailable = HTTPError(legacy, 503, "unavailable", {}, None)
        check_fetch(False, {legacy: unavailable}, [legacy], unavailable)

        for result in (
            b"new",
            HTTPError(upstream, 404, "missing", {}, None),
            HTTPError(upstream, 503, "unavailable", {}, None),
            URLError("offline"),
            TimeoutError("timeout"),
        ):
            check_fetch(True, {frozen: b"old", legacy: b"old", upstream: result}, [frozen])
            error = ValueError if result == b"new" else result
            check_fetch(False, {upstream: result}, [legacy, upstream], error)

        failure = subprocess.CalledProcessError(2, ["bash", "transfer.sh", "cn-oss-exists", v1_key])
        with (
            patch.object(snapshot, "exists", side_effect=failure) as probe,
            patch.object(snapshot, "fetch") as get,
            self.assertRaises(subprocess.CalledProcessError) as error,
        ):
            snapshot.fetch_locked(lock, expected, path, self.config)
        self.assertIs(error.exception, failure)
        probe.assert_called_once_with("cn-oss", v1_key)
        get.assert_not_called()

    def test_publish_blocks_failure_then_promotes_verified_candidate(self):
        registry, plan, licenses = self.inputs()
        publish.sign_routes(self.site, self.root, self.keys["mirrors"], self.config)
        for name, data in (("registry", registry), ("release", plan), ("licenses", licenses)):
            env.write(self.assets / f"{name}.json", data)

        def gate(candidate, snap, report):
            channel, staged = env.read_channel(candidate, "nightly", self.root)
            self.assertEqual(snap, staged)
            self.assertFalse(staged["provenance"]["verified_gcd_e2e"])
            env.write(
                report / "result.json", {"snapshot_digest": channel["latest"]["snapshot_digest"]}
            )

        def attempt(name):
            report = self.work / name
            return publish.publish(
                "nightly",
                self.site,
                self.root,
                self.keys["nightly"],
                self.assets,
                self.work,
                self.config,
                report,
            )

        with (
            patch.object(objects, "transfer", self.transfer),
            patch.object(objects, "fetch", self.fetch),
            patch.object(snapshot, "fetch", self.fetch),
            patch.object(pdk, "fetch", self.fetch),
        ):
            with (
                patch.object(publish, "combination", side_effect=ValueError("failed")),
                self.assertRaises(ValueError),
            ):
                attempt("bad")
            self.assertFalse((self.site / "v1/channels/nightly.json").exists())
            with patch.object(publish, "combination", gate):
                files = attempt("good")
            self.assertEqual(files[-1].name, "nightly.json")
            channel, snap = env.read_channel(self.site, "nightly", self.root)
            self.assertTrue(snap["provenance"]["verified_gcd_e2e"])
            self.assertEqual(env.load(self.work / "good/manifest.json"), snap)
            self.puts.clear()
            with (
                patch.object(publish, "transfer", self.transfer),
                patch.object(publish, "fetch", self.fetch),
            ):
                publish.promote(self.site, files, self.config)
            self.assertEqual(self.puts[0][1], channel["latest"]["snapshot_path"])
            self.assertEqual(self.puts[-1][1], "v1/channels/nightly.json")
            self.assertEqual(attempt("unchanged"), [])
            self.assertFalse((self.work / "unchanged").exists())

    def test_control_copy_rejects_split_brain(self):
        key = "v1/channels/nightly.json"
        url = "https://release.openecos.com/" + key

        def guard(mode="nightly"):
            publish.check_control_copy(self.site, self.config, mode)

        with (
            patch("publish.exists", return_value=False) as exists,
            patch("publish.fetch_origin") as origin,
            patch("publish.fetch", side_effect=self.fetch) as public,
        ):
            guard()
            exists.assert_called_once_with("cn-oss", key)
            exists.return_value = True
            with self.assertRaisesRegex(ValueError, "missing version ledger"):
                guard()
            origin.assert_not_called()

            self.remote[url] = b"existing version"
            path = self.site / key
            path.parent.mkdir(parents=True)
            path.write_bytes(self.remote[url])
            origin.return_value = objects.hash_stream(io.BytesIO(self.remote[url]))
            guard()
            self.assertEqual(origin.call_args.args[:2], ("cn-oss", key))
            # The CDN still serves the ledger bytes after the origin advances.
            origin.return_value = objects.hash_stream(io.BytesIO(b"advanced on R2"))
            with self.assertRaisesRegex(ValueError, "mismatch"):
                guard()

            origin.reset_mock()
            exists.return_value = False
            (path.parent / "alpha.json").write_bytes(b"alpha")
            for mode in ("alpha", "nightly"):
                with self.assertRaisesRegex(ValueError, "run sync-r2 --apply first"):
                    guard(mode)
            (self.site / "v1/mirrors.json").write_bytes(b"mirrors")
            with patch("sys.stderr", new_callable=io.StringIO) as warnings:
                guard("mirrors")
                self.assertIn("Warning: cn-oss missing v1/mirrors.json", warnings.getvalue())
            exists.side_effect = subprocess.CalledProcessError(2, "probe")
            with self.assertRaises(subprocess.CalledProcessError) as error:
                guard()
            self.assertEqual(error.exception.returncode, 2)
            origin.assert_not_called()
            public.assert_not_called()

    def backfill_fixture(self):
        publish.sign_routes(self.site, self.root, self.keys["mirrors"], self.config)
        self.r2 = self.config["mirrors"]["cn-oss"]["base_url"] + "/"
        self.object_keys = []
        self.sources = []
        components = {}
        for name in ("core", "tool"):
            data = name.encode()
            comp = dict(archive_name=name + ".tar.gz", **objects.hash_stream(io.BytesIO(data)))
            mirrors = []
            for mid in ("cn-oss", "global-github"):
                route = self.config["mirrors"][mid]
                key = objects.object_key(route, comp)
                url = route["base_url"] + "/" + key
                mirrors.append(dict(mirror_id=mid, url=url))
                if mid == "global-github":
                    self.remote[url] = data
                    self.sources.append(url)
                else:
                    self.object_keys.append(key)
            components[name] = comp | {"mirrors": mirrors}
        self.object_keys.sort()
        for channel, tag in (("alpha", "v1"), ("nightly", "n1"), ("nightly", "n2")):
            snap = dict(
                channel=channel,
                release_tag=tag,
                published_at=env.stamp(env.now()),
                compatibility=dict(ecc_version="1", ecc_commit="a" * 40),
                provenance={},
                components=components if tag == "n2" else {"core": components["core"]},
            )
            old, _ = publish.previous(self.site, channel, self.root)
            role = "stable" if channel == "alpha" else channel
            publish.point(self.site, snap, old, self.root, self.keys[role])
        binary = self.site / "v1/bootstrap/ecosup-linux-x86_64"
        binary.parent.mkdir()
        binary.write_bytes(b"bootstrap")
        binary.with_suffix(".sha256").write_bytes(checksums({binary.name: binary.read_bytes()}))
        self.bootstrap = [f"v1/bootstrap/{binary.name}{ext}" for ext in ("", ".sha256")]
        self.snapshots = sorted(self.site.glob("v1/snapshots/*.json"))
        self.file_keys = [p.relative_to(self.site).as_posix() for p in self.snapshots] + [
            "v1/compat/nightly-releases.json",
            "v1/channels/alpha.json",
            "v1/channels/nightly.json",
            "v1/channels/stable.json",
            "v1/mirrors.json",
            *self.bootstrap,
        ]
        self.downloads = []
        self.readbacks = []
        self.origin_overrides = {}

        def exists(mid, key):
            self.assertEqual(mid, "cn-oss")
            return key in self.origin_overrides or self.r2 + key in self.remote

        def fetch_origin(mid, key, output):
            self.assertEqual(mid, "cn-oss")
            data = self.origin_overrides.get(key, self.remote.get(self.r2 + key))
            output.write_bytes(data)
            return objects.hash_stream(io.BytesIO(data))

        def create(mid, key, path):
            self.assertEqual(mid, "cn-oss-create")
            self.assertFalse(exists("cn-oss", key))
            self.transfer("cn-oss", key, path)

        def fetch(url, expected, output=None):
            if output is not None:
                self.downloads.append(url)
            else:
                self.assertIn(url, self.remote, "anonymous probe of absent object")
            return self.fetch(url, expected, output)

        def readback(url, expected, **kwargs):
            self.assertEqual(list(self.work.glob("backfill-*")), [])
            self.readbacks.append(url)
            return objects.readback(url, expected, **kwargs)

        self.enterContext(patch("publish.exists", side_effect=exists))
        self.origin_mock = self.enterContext(
            patch("publish.fetch_origin", side_effect=fetch_origin)
        )
        self.create_mock = self.enterContext(patch("publish.transfer", side_effect=create))
        self.enterContext(patch("publish.readback", side_effect=readback))
        self.enterContext(patch("objects.fetch", side_effect=fetch))
        self.fetch_mock = self.enterContext(patch("publish.fetch", side_effect=fetch))

    def sync(self, apply=True):
        return publish.sync_r2(self.site, self.root, self.work, self.config, apply=apply)

    def test_sync_r2_empty_then_idempotent(self):
        self.backfill_fixture()
        original = {key: (self.site / key).read_bytes() for key in self.file_keys}
        empty = dict(
            dry_run=True,
            objects_uploaded=0,
            objects_skipped=0,
            objects_missing=2,
            files_uploaded=0,
            files_skipped=0,
            files_missing=10,
        )
        self.assertEqual(self.sync(False), empty)
        self.assertEqual(self.puts, [])
        self.fetch_mock.assert_not_called()
        self.assertEqual(
            self.sync(),
            dict(
                dry_run=False,
                objects_uploaded=2,
                objects_skipped=0,
                objects_missing=0,
                files_uploaded=10,
                files_skipped=0,
                files_missing=0,
            ),
        )
        keys = self.object_keys + self.file_keys
        self.assertEqual(self.puts, [("cn-oss", key) for key in keys])
        self.assertCountEqual(self.downloads, self.sources)
        self.assertEqual(self.readbacks, [self.r2 + key for key in keys])
        self.assertEqual(list(self.work.glob("backfill-*")), [])
        self.puts.clear()
        self.downloads.clear()
        self.readbacks.clear()
        self.assertEqual(
            self.sync(),
            dict(
                dry_run=False,
                objects_uploaded=0,
                objects_skipped=2,
                objects_missing=0,
                files_uploaded=0,
                files_skipped=10,
                files_missing=0,
            ),
        )
        self.assertEqual((self.puts, self.downloads), ([], []))
        self.assertEqual(self.readbacks, [self.r2 + key for key in keys])
        self.assertEqual([c.args[1] for c in self.origin_mock.call_args_list], self.file_keys)
        for mode in ("alpha", "nightly", "mirrors"):
            publish.check_control_copy(self.site, self.config, mode)
        for key, data in original.items():
            self.assertEqual((self.site / key).read_bytes(), data)
            self.assertEqual(self.remote[self.r2 + key], data)
        url = self.r2 + "v1/channels/alpha.json"
        self.remote[url] = b"newer"
        with self.assertRaisesRegex(ValueError, "mismatch"):
            self.sync()
        self.assertEqual(self.puts, [])
        self.assertEqual(self.remote[url], b"newer")

    def test_sync_r2_cli_preserves_newer_bootstrap(self):
        self.backfill_fixture()
        binary, checksum = self.bootstrap
        newer = {binary: b"newer", checksum: checksums({Path(binary).name: b"newer"})}
        for key, data in newer.items():
            self.remote[self.r2 + key] = data
        trust = self.work / "trust.json"
        env.write(trust, self.root)
        argv = ["publish.py", "sync-r2", "--site", str(self.site), "--trust-root", str(trust)]
        for apply in (False, True):
            with (
                patch.object(sys, "argv", argv + (["--apply"] if apply else [])),
                patch("sys.stdout", new_callable=io.StringIO) as output,
            ):
                publish.main()
                summary = json.loads(output.getvalue())
                self.assertEqual(summary["dry_run"], not apply)
                self.assertEqual(summary["files_skipped"], 2)
                self.assertEqual(summary["files_uploaded" if apply else "files_missing"], 8)
                if not apply:
                    self.assertEqual(self.readbacks, [])
        for key, data in newer.items():
            self.assertEqual(self.remote[self.r2 + key], data)
            self.assertNotIn(("cn-oss", key), self.puts)
        self.assertEqual(self.readbacks[-2:], [self.r2 + key for key in self.bootstrap])

    def test_sync_r2_rejects_broken_existing_object_before_upload(self):
        self.backfill_fixture()
        url = self.r2 + self.object_keys[-1]
        self.remote[url] = b"corrupt"
        with self.assertRaisesRegex(ValueError, "mismatch"):
            self.sync()
        self.assertEqual(self.readbacks, [url])
        self.assertEqual(self.downloads, [])
        self.create_mock.assert_not_called()

    def test_sync_r2_checks_origin_before_any_upload(self):
        self.backfill_fixture()
        for key in ("v1/channels/stable.json", "v1/mirrors.json"):
            with self.subTest(key=key):
                self.remote[self.r2 + key] = (self.site / key).read_bytes()
                self.origin_overrides = {key: b"advanced on R2"}
                with self.assertRaisesRegex(ValueError, "mismatch"):
                    self.sync()
                self.assertEqual(self.origin_mock.call_args.args[:2], ("cn-oss", key))
                self.assertEqual(self.readbacks, [])
                self.fetch_mock.assert_not_called()
                self.create_mock.assert_not_called()

    def test_sync_r2_rejects_remote_only_control_before_upload(self):
        self.backfill_fixture()
        key = "v1/channels/stable.json"
        self.remote[self.r2 + key] = (self.site / key).read_bytes()
        (self.site / key).unlink()
        with self.assertRaisesRegex(ValueError, f"missing version ledger for {key}"):
            self.sync()
        self.create_mock.assert_not_called()
        self.fetch_mock.assert_not_called()

    def test_sync_r2_rejects_remote_only_half_bootstrap_before_upload(self):
        self.backfill_fixture()
        shutil.rmtree(self.site / "v1/bootstrap")
        self.origin_overrides[self.bootstrap[0]] = b"binary"
        with self.assertRaisesRegex(ValueError, "incomplete bootstrap pair on cn-oss"):
            self.sync()
        self.create_mock.assert_not_called()
        self.fetch_mock.assert_not_called()

    def test_sync_r2_verifies_remote_only_bootstrap(self):
        self.backfill_fixture()
        for key in self.bootstrap:
            self.remote[self.r2 + key] = (self.site / key).read_bytes()
        shutil.rmtree(self.site / "v1/bootstrap")
        self.assertEqual(self.sync()["files_skipped"], 2)
        self.assertEqual([c.args[1] for c in self.origin_mock.call_args_list], self.bootstrap)
        self.assertEqual(self.readbacks[-2:], [self.r2 + key for key in self.bootstrap])
        for key in self.bootstrap:
            self.assertNotIn(("cn-oss", key), self.puts)
        self.assertFalse((self.site / "v1/bootstrap").exists())

    def test_sync_r2_uploads_bootstrap_pair_before_readback(self):
        self.backfill_fixture()
        binary, checksum = self.bootstrap
        fetch = self.fetch_mock.side_effect

        def fail_binary(url, expected, output=None):
            if url == self.r2 + binary:
                raise ValueError("binary readback failed")
            return fetch(url, expected, output)

        self.fetch_mock.side_effect = fail_binary
        with self.assertRaisesRegex(ValueError, "binary readback failed"):
            self.sync()
        self.assertEqual(self.puts[-2:], [("cn-oss", binary), ("cn-oss", checksum)])
        self.assertEqual(self.readbacks[-1], self.r2 + binary)

    def test_sync_r2_rejects_broken_origin_bootstrap_before_upload(self):
        self.backfill_fixture()
        binary, checksum = self.bootstrap
        for pair, reason in (
            ({binary: b"newer"}, "incomplete"),
            ({checksum: b"checksum"}, "incomplete"),
            ({binary: b"newer", checksum: (self.site / checksum).read_bytes()}, "inconsistent"),
            ({binary: b"", checksum: checksums({Path(binary).name: b""})}, "inconsistent"),
        ):
            with self.subTest(pair=pair):
                self.origin_overrides = pair
                with self.assertRaisesRegex(ValueError, f"{reason} bootstrap pair on cn-oss"):
                    self.sync()
                self.assertEqual(self.readbacks, [])
                self.fetch_mock.assert_not_called()
                self.create_mock.assert_not_called()

    def test_sync_r2_rejects_expired_channel_before_upload(self):
        self.backfill_fixture()
        with (
            patch.object(env, "now", return_value=env.now() + timedelta(days=32)),
            self.assertRaisesRegex(ValueError, "expired metadata"),
        ):
            self.sync()
        self.origin_mock.assert_not_called()
        self.create_mock.assert_not_called()

    def check_expiry_during_transfer(self, key, role):
        self.backfill_fixture()
        path = self.site / key
        doc = env.load(path)
        start = env.now()
        doc["payload"]["expires_at"] = env.stamp(start + timedelta(hours=1))
        env.write(path, env.sign(doc["kind"], doc["payload"], self.root, *self.keys[role]))

        def clock():
            return start + timedelta(hours=2) if self.downloads else start

        with (
            patch.object(env, "now", side_effect=clock),
            self.assertRaisesRegex(ValueError, "expired metadata"),
        ):
            self.sync()
        self.assertEqual(self.puts, [("cn-oss", key) for key in self.object_keys])
        self.assertEqual(self.readbacks, [self.r2 + key for key in self.object_keys])

    def test_sync_r2_rejects_channel_expiring_during_transfer(self):
        self.check_expiry_during_transfer("v1/channels/stable.json", "stable")

    def test_sync_r2_rejects_mirrors_expiring_during_transfer(self):
        self.check_expiry_during_transfer("v1/mirrors.json", "mirrors")

    def test_sync_r2_preflights_every_missing_source(self):
        self.backfill_fixture()
        with (
            patch(
                "publish.backfill_source", side_effect=[self.sources[0], ValueError("no source")]
            ),
            self.assertRaisesRegex(ValueError, "no source"),
        ):
            self.sync()
        self.fetch_mock.assert_not_called()
        self.create_mock.assert_not_called()

    def test_sync_r2_rejects_bad_public_snapshot_before_pointers(self):
        self.backfill_fixture()
        key = self.file_keys[0]
        self.origin_overrides[key] = (self.site / key).read_bytes()
        self.remote[self.r2 + key] = b"corrupt"
        with self.assertRaisesRegex(ValueError, "mismatch"):
            self.sync()
        self.assertEqual(self.readbacks[-1], self.r2 + key)
        self.assertEqual(self.puts, [("cn-oss", key) for key in self.object_keys])

    def test_sync_r2_preflight_fails_before_upload(self):
        self.backfill_fixture()
        binary, checksum = [self.site / key for key in self.bootstrap]
        snapshot = self.snapshots[-1]
        doc = env.load(snapshot)
        doc["signatures"][0]["sig"] = "AAAA"
        for path, data in (
            (snapshot, env.canonical(doc)),
            (snapshot.with_name("wrong.json"), snapshot.read_bytes()),
            (self.site / "v1/channels/unknown.json", b"{}"),
            (self.site / "v1/compat/nightly-releases.json", b"{}"),
            (checksum, b"bad"),
            (binary, b""),
            (checksum, None),
            (binary, None),
        ):
            with self.subTest(path=path, missing=data is None):
                original = path.read_bytes() if path.exists() else None
                if data is None:
                    path.unlink()
                else:
                    path.write_bytes(data)
                with self.assertRaises(ValueError):
                    self.sync()
                if original is None:
                    path.unlink()
                else:
                    path.write_bytes(original)
                self.assertEqual(self.puts, [])
                self.fetch_mock.assert_not_called()
        pointer, _ = env.read_channel(self.site, "nightly", self.root)
        pointer["history"][0]["tag"] = "wrong"
        env.write(
            self.site / "v1/channels/nightly.json",
            env.sign("channel", pointer, self.root, *self.keys["nightly"]),
        )
        with self.assertRaisesRegex(ValueError, "snapshot pointer mismatch"):
            self.sync()
        self.assertEqual(self.puts, [])

    def test_sync_r2_rejects_bad_source_or_readback(self):
        self.backfill_fixture()
        self.remote[self.sources[0]] = b"tampered"
        with self.assertRaisesRegex(ValueError, "mismatch"):
            self.sync()
        self.assertEqual(list(self.work.glob("backfill-*")), [])
        self.assertTrue(all(key in self.object_keys for _, key in self.puts))
        self.remote[self.sources[0]] = b"core"
        with patch("objects.fetch", side_effect=ValueError("corrupt readback")):
            with self.assertRaisesRegex(ValueError, "corrupt readback"):
                self.sync()
        self.assertTrue(all(key in self.object_keys for _, key in self.puts))
        self.assertEqual(list(self.work.glob("backfill-*")), [])

    def test_backfill_manifest_rejects_incorrect_signed_cn_oss_url(self):
        self.backfill_fixture()
        route = self.config["mirrors"]["cn-oss"]
        snap = env.read_channel(self.site, "alpha", self.root)[1]
        core = snap["components"]["core"]
        core["archive_name"] = "other.tar.gz"
        key = objects.object_key(route, core)
        core["mirrors"] = [dict(mirror_id="cn-oss", url=f"https://wrong.example/{key}")]
        path = self.site / f"v1/snapshots/{env.digest(snap)}.json"
        env.write(path, env.sign("snapshot", snap, self.root, *self.keys["stable"]))
        with self.assertRaisesRegex(ValueError, f"incorrect cn-oss URL for {key}"):
            publish.backfill_manifest(self.site, self.root, route)

    def test_sync_r2_source_selection_and_conflicts(self):
        self.backfill_fixture()
        route = self.config["mirrors"]["cn-oss"]
        components, _, _ = publish.backfill_manifest(self.site, self.root, route)
        key, comp = next(iter(components.items()))
        github = comp["mirrors"].pop("global-github")
        with self.assertRaisesRegex(ValueError, "no enabled source"):
            publish.backfill_source(key, comp, self.config)
        cnb = self.config["mirrors"]["cn-cnb"]
        comp["mirrors"]["cn-cnb"] = cnb["base_url"] + "/" + objects.object_key(cnb, comp)
        with self.assertRaisesRegex(ValueError, "no enabled source"):
            publish.backfill_source(key, comp, self.config)
        cnb["enabled"] = True
        self.assertEqual(publish.backfill_source(key, comp, self.config), comp["mirrors"]["cn-cnb"])
        comp["mirrors"]["global-github"] = github
        self.assertEqual(publish.backfill_source(key, comp, self.config), github)
        self.config["mirrors"]["global-github"]["base_url"] = "https://other.example.com"
        with self.assertRaisesRegex(ValueError, "incorrect global-github URL"):
            self.sync(False)
        snap = env.read_channel(self.site, "alpha", self.root)[1]
        core = snap["components"]["core"]
        for override in (
            {"size": 0},
            {"chunk_sha256s": []},
            {"mirrors": [{"mirror_id": "global-github", "url": "https://bad"}]},
        ):
            extra = snap | {"components": {"core": core | override}}
            path = self.site / f"v1/snapshots/{env.digest(extra)}.json"
            env.write(path, env.sign("snapshot", extra, self.root, *self.keys["stable"]))
            with self.assertRaisesRegex(ValueError, "conflicting"):
                self.sync()
            path.unlink()
        self.assertEqual(self.puts, [])

    def test_sync_r2_workflow(self):
        workflow = (NIX.parent / ".github/workflows/publish-v1.yml").read_text()
        self.assertIn("options: [mirrors, prune, renew-alpha, sync-r2]", workflow)
        self.assertIn(
            "environment: v1-${{ (inputs.channel == 'renew-alpha' || "
            "inputs.channel == 'sync-r2') && 'alpha'",
            workflow,
        )
        guarded = workflow.split('if [[ "$MODE" != sync-r2 && "$MODE" != prune ]]; then')[1].split(
            "fi\n"
        )[0]
        self.assertIn('key="$(mktemp)"', guarded)
        self.assertIn('--private "$key" --key-id "$KEY_ID"', guarded)
        self.assertEqual(workflow.count("--private"), 1)
        self.assertEqual(workflow.count("--key-id"), 1)
        self.assertIn(
            'if [[ "$MODE" != prune || "$PRUNE" == true ]]; then flags+=(--apply)', workflow
        )
        self.assertIn("unset PRIVATE_KEY", workflow)

    def test_bad_pdk_file(self):
        name = "gds/demo.gds"
        path = self.work / "input"
        path.write_bytes(archive({name: b"tampered"}))
        with pdk.pack(self.work / "out") as tar, self.assertRaisesRegex(ValueError, "SHA mismatch"):
            pdk.split_package(
                path, "IP/IO", {"IP/IO/" + name: sha(b"expected")}, set(), {"gds": tar}
            )

    def test_combination_must_report_every_stage(self):
        snap = {
            "channel": "nightly",
            "release_tag": "test",
            "compatibility": {},
            "provenance": {},
            "components": {},
        }
        report = self.work / "report"
        report.mkdir()
        result = dict.fromkeys(publish.GATES, True) | {
            "snapshot_digest": env.digest(snap),
            "compatibility": {},
        }
        for d in ("licenses", "sources"):
            (report / d).mkdir()
            (report / d / "info").write_text("evidence")
        env.write(report / "sbom.spdx.json", {"packages": ["ecc"]})
        with (
            patch.dict(os.environ, GCD_GATE_IMAGE="gate@sha256:" + "a" * 64),
            patch.object(subprocess, "run") as run,
        ):
            for stage in publish.GATES:
                env.write(report / "result.json", result | {stage: False})
                with self.assertRaises(ValueError):
                    publish.combination(self.site, snap, report)
            env.write(report / "result.json", result)
            publish.combination(self.site, snap, report)
            self.assertIn("HOME=/tmp/home", run.call_args.args[0])
            self.assertIn("USER=ecos", run.call_args.args[0])
            self.assertIn("LOGNAME=ecos", run.call_args.args[0])
            publish.compliance(report, snap)
            for file in ("THIRD_PARTY_NOTICES", "manifest.json", "provenance.json"):
                self.assertTrue((report / file).exists())

    def test_placeopt_ci_and_studio_staging(self):
        prefix = "ecc-placeopt-v0.1.0-linux-x86_64-cpu"
        package = self.work / prefix
        exe = package / "bin/ecc-placeopt"
        manifest = package / "share/ecc-placeopt/build-manifest.json"
        opensta_lic = package / "share/ecc-placeopt/licenses/LICENSE.opensta"
        exe.parent.mkdir(parents=True)
        manifest.parent.mkdir(parents=True)
        opensta_lic.parent.mkdir(parents=True)
        exe.write_text('#!/bin/sh\ntest "$*" = --version || test "$*" = --help\n')
        exe.chmod(0o755)
        manifest.write_text(
            '{"opensta_linked":true,"profile":"cpu-opensta","timing_backend_capabilities":["opensta","ista_inc"]}'
        )
        opensta_lic.write_text("GNU GENERAL PUBLIC LICENSE Version 3\n")
        tarball = self.work / (prefix + ".tar.gz")
        with tarfile.open(tarball, "w:gz") as tar:
            tar.add(package, arcname=prefix)
        script = """
        set -euo pipefail
        source nightly/lib/common.sh
        source nightly/scripts/ecc-placeopt.sh
        source nightly/scripts/ecos-studio.sh
        nightly_latest_green_run() { echo "42 $COMMIT"; }
        nightly_gh_deps() {
            test "$*" = "run download 42 --repo openecos-projects/ecc-placeopt --name ecc-placeopt-linux-x86_64-cpu --dir $9"
            mkdir -p "$9"
            cp "$ARCHIVE" "$9/"
            nightly_sha256_sidecar "$9/$(basename "$ARCHIVE")"
        }
        git() { test "$1" = ls-remote; }
        nightly_recipe_ecc_placeopt
        nightly_studio_stage_placeopt "$WORK"
        test "$ECC_PLACEOPT_BINARY" = "$CHIPCOMPILER_ECC_PLACEOPT_ROOT/bin/ecc-placeopt"
        "$ECC_PLACEOPT_BINARY" --version
        """
        sha = "a" * 40
        subprocess.run(
            ["bash", "-c", script],
            cwd=NIX.parent,
            check=True,
            env=os.environ
            | dict(
                NIGHTLY_DATE="20261215",
                NIGHTLY_FORCE="1",
                NIGHTLY_PREVIOUS="unused",
                NIGHTLY_ASSETS_DIR=str(self.assets),
                NIGHTLY_TAG_BODY_RE="fixture",
                NIGHTLY_DEPS_TOKEN="fixture",
                ARCHIVE=str(tarball),
                WORK=str(self.work),
                COMMIT=sha,
            ),
        )
        staged, root = snapshot.nightly_file(self.assets, "ecc-placeopt", self.work)
        self.assertEqual(root, prefix)
        self.assertEqual(staged.read_bytes(), tarball.read_bytes())
        self.assertEqual((self.assets / "ecc-placeopt.commit").read_text().strip(), sha)

    def test_shell_recipe_stages_plan_without_bundle(self):
        sha = "b" * 40
        prior = self.work / "prior.json"
        tools = {
            name: {"commit": sha, "version": "1.2.3"}
            for name in ("ecc", "ecc-placeopt", "kepler-formal", "ecos-studio", "pdk")
        }
        env.write(prior, {"provenance": {"recipe_tree": "unchanged", "tools": tools}})
        lock = self.work / "oss-lock"
        lock.write_text(
            '#!/bin/sh\ntest "$3" = ' + sha + " || exit 1\necho 2026-10-14 " + "a" * 64 + "\n"
        )
        lock.chmod(0o755)
        rules = tomllib.loads((NIX / "toolchain.toml").read_text())
        script = """
        set -euo pipefail
        source nightly/lib/common.sh
        source nightly/scripts/release.sh
        if nightly_tool_should_build ecc "$COMMIT"; then exit 1; fi
        nightly_tool_should_build ecc changed
        nightly_repo_tag() { echo v0.1.0-nightly.20261215; }
        nightly_effective_head() { echo "$COMMIT"; }
        nightly_recipe_release
        """
        subprocess.run(
            ["bash", "-c", script],
            cwd=NIX.parent,
            check=True,
            env=os.environ
            | {
                "COMMIT": sha,
                "NIGHTLY_RECIPE_TREE": "unchanged",
                "NIGHTLY_PREVIOUS": str(prior),
                "NIGHTLY_ASSETS_DIR": str(self.assets),
                "NIGHTLY_TAG_BODY_RE": rules["nightly"]["tag_re"],
                "NIGHTLY_BUNDLE": "0",
                "NIGHTLY_FORCE": "0",
                "ECC_OSS_LOCK": str(lock),
            },
        )
        plan = env.load(self.assets / "release.json")
        self.assertFalse(any(t["fresh"] for t in plan["tools"].values()))
        self.assertEqual(plan["oss"]["date"], "2026-10-14")
        self.assertEqual(list(self.assets.iterdir()), [self.assets / "release.json"])

    def test_cron_tag_and_same_day_collision(self):
        workflow = (NIX.parent / ".github/workflows/nightly.yml").read_text()
        self.assertIn('cron: "41 18 * * *"', workflow)
        rules = tomllib.loads((NIX / "toolchain.toml").read_text())
        script = """
        set -eu
        source nightly/lib/common.sh
        git() { printf 'x refs/tags/v0.1.0-nightly.20261215\\nx refs/tags/v0.1.0-nightly.20261215.2\\n'; }
        nightly_repo_tag
        """
        tag = subprocess.check_output(
            ["bash", "-c", script],
            cwd=NIX.parent,
            text=True,
            env=os.environ
            | {"NIGHTLY_TAG_BODY_RE": rules["nightly"]["tag_re"], "NIGHTLY_DATE": "20261215"},
        ).strip()
        self.assertEqual(tag, "v0.1.0-nightly.20261215.3")


if __name__ == "__main__":
    unittest.main()
