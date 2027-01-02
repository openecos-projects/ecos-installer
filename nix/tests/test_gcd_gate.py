"""Offline acceptance tests with a local object store and signed publication fixtures."""

import base64
import gzip
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import threading
import unittest
from http.client import HTTPConnection, HTTPMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.request import Request

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "docker/gcd-gate/run-gate.py"
spec = importlib.util.spec_from_file_location("gate", SCRIPT)
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
sys.path.insert(0, str(ROOT / "nix/scripts"))
import envelope
import publish

BODY = b"example object" * 10000


def sdist(extra=None, omit=None, version="0.30.2"):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        for name, data in (
            ("PKG-INFO", f"Name: klayout\nVersion: {version}\n".encode()),
            ("LICENSE", b"GNU General Public License\n"),
            ("src/db.cc", b"int db() { return 1; }\n"),
        ):
            if name == omit:
                continue
            entry = tarfile.TarInfo(f"klayout-{version}/{name}")
            entry.size = len(data)
            tar.addfile(entry, io.BytesIO(data))
        if extra:
            tar.addfile(extra)
    return gzip.compress(stream.getvalue(), mtime=0)


ARCHIVE = sdist()
ARCHIVE_HASH = hashlib.sha256(ARCHIVE).hexdigest()
HASH = hashlib.sha256(BODY).hexdigest()
OBJECT = f"/v1/objects/sha256/{HASH}/ecc.tar.gz"
PROFILES = ["ics55-9t-lite", "ics55-9t-standard", "ics55-9t-full"]
CCS = "ics55-9t-ccs"
VERSION = {
    "schema_version": 2,
    "version": "0.8.0",
    "commit": "a" * 40,
    "cli_protocol_version": 2,
    "workspace_schema_version": 3,
    "pdk_schema": "ics55-v2",
    "supported_pdk_profiles": PROFILES,
}
VERIFY = {
    "pdk": "verify",
    "status": "pass",
    "detected_pdk_profile": "ics55-9t-standard",
    "detected_pdk_extensions": [],
    "available_ccs_packages": [],
}
PROBE = {
    "schemaVersion": 1,
    "serverName": "ecc-mcp",
    "contractMajor": 1,
    "contractDigest": "f" * 64,
    "backendAvailable": True,
    "frontendAvailable": True,
    "agentVersion": "0.1.0",
    "contractVersion": "1.0.0",
    "protocolVersions": ["2025-06-18"],
    "profiles": ["studio"],
    "tools": ["ecc"],
    "cloudProxyAvailable": False,
    "missingCapabilities": [],
    "eccVersion": f"ecc {VERSION['version']}",
    "eccFeVersion": None,
    "frontendOperations": ["compile"],
}
COMPAT = {
    "ecc_version": "0.8.0",
    "ecc_commit": "a" * 40,
    "ecos_agent_version": "0.1.0",
    "ecos_agent_contract_major": 1,
    "cli_protocol_version": 2,
    "workspace_schema_version": 3,
    "pdk_schema": "ics55-v2",
    "default_pdk_profile": "ics55-9t-standard",
    "pdk_supported_profiles": [*PROFILES, CCS],
}


class ObjectHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append((self.path, self.headers))
        route = "/" + self.path.split("/")[1]
        if route == "/redirect":
            self.send_response(302)
            self.send_header("Location", "http://localhost:1/blocked")
            self.end_headers()
            return
        if route == "/broken":
            self.send_error(503)
            return
        partial = self.headers.get("Range") == "bytes=10-"
        data = BODY[10:] if partial else BODY
        if self.path == "/opensta.tar.gz":
            data = self.server.opensta
        if self.path == "/source.tar.gz":
            data = self.server.archive
        self.send_response(206 if partial else 200)
        if partial:
            self.send_header("Content-Range", f"bytes 10-{len(BODY) - 1}/{len(BODY)}")
        if route == "/encoded":
            self.send_header("Content-Encoding", "gzip")
        if route == "/html":
            self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.site = self.root / "candidate"
        self.report = self.root / "report"
        self.project = self.root / "gcd-project"
        self.ws = self.project / "gcd-gate"
        self.snap = {
            "schema_version": 1,
            "channel": "nightly",
            "release_tag": "v0.8.0-nightly.20261225",
            "published_at": envelope.stamp(envelope.now()),
            "platform": "linux-x86_64",
            "compatibility": COMPAT.copy(),
            "pdk_profiles": {CCS: []},
            "suites": {
                "ecc_only": ["ecc"],
                "backend_default": ["ecc", "kepler-formal", "ecc-placeopt"],
                "studio_agent": [
                    "ecc",
                    "ecc-placeopt",
                    "ecos-agent",
                    "ecc-fe",
                    "slang",
                    "verilator",
                ],
            },
            "components": {
                cid: {
                    "version": version,
                    "archive_name": cid + ".tar.gz",
                    "size": len(BODY),
                    "archive_sha256": HASH,
                    "tree_sha256": char * 64,
                    "read_only_data": False,
                    "license": "Apache-2.0",
                    "commit": "a" * 40,
                    "mirrors": [],
                }
                for cid, version, char in (
                    ("ecc", "0.8.0", "a"),
                    ("kepler-formal", "1.0", "b"),
                    ("ecc-placeopt", "0.1.0", "1"),
                    ("ecos-agent", "0.1.0", "c"),
                    ("ecc-fe", "1.0", "d"),
                    ("slang", "1.0", "e"),
                    ("verilator", "1.0", "f"),
                )
            },
        }

        self.snap["components"]["ecc-placeopt"]["license"] = "GPL-3.0-or-later"

    def upstream(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), ObjectHandler)
        server.requests = []
        self.server = server
        server.archive = ARCHIVE
        thread = threading.Thread(
            target=server.serve_forever,
            args=(0.05,),
            daemon=True,
        )
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.requests = server.requests
        self.base = f"http://127.0.0.1:{server.server_port}"
        self.config = envelope.load(publish.MIRRORS)
        self.config["mirrors"]["cn-oss"].update(base_url=self.base + "/ok")
        self.config["mirrors"]["global-github"].update(
            base_url=self.base + "/broken",
            object_path="v1/objects/sha256/{sha256}/{name}",
        )
        for component in self.snap["components"].values():
            path = OBJECT.replace("ecc.tar.gz", component["archive_name"])
            component["mirrors"] = [
                {"mirror_id": "cn-oss", "url": self.base + "/ok" + path},
                {"mirror_id": "global-github", "url": self.base + "/broken" + path},
            ]


class ProxyTests(Fixture):
    def setUp(self):
        super().setUp()
        self.upstream()
        gate.write(self.site / "v1/mirrors.json", {"payload": self.config})
        self.mirrors = self.snap["components"]["ecc"]["mirrors"]
        env = patch.dict(
            os.environ,
            ECOS_GATE_MIRROR_ORDER="",
            NO_PROXY="127.0.0.1",
            no_proxy="127.0.0.1",
        )
        env.start()
        self.addCleanup(env.stop)

    def get(self, path, headers=None, insecure=True):
        with gate.CandidateMirrorServer(self.site, self.snap, insecure) as server:
            client = HTTPConnection(*server.server_address, timeout=5)
            try:
                client.request("GET", path, headers=headers or {})
                response = client.getresponse()
                return response.status, response.headers, response.read()
            finally:
                client.close()

    def test_control_file_and_rejections(self):
        for path in (
            "/v1/mirrors.json",
            "/v1/channels/nightly.json",
            f"/v1/snapshots/{HASH}.json",
        ):
            file = self.site / path[1:]
            if not file.exists():
                gate.write(file, {"payload": "exact bytes"})
            status, _, data = self.get(path)
            self.assertEqual((status, data), (200, file.read_bytes()))
        (self.site / "v1/channels/alpha.json").symlink_to("../mirrors.json")
        for path in (
            "/v1/../mirrors.json",
            "/v1/%2e%2e/other",
            "/v1/channels/alpha.json",
            OBJECT + "x",
            OBJECT.replace(HASH, "f" * 64),
        ):
            self.assertEqual(self.get(path)[0], 404)
        self.assertFalse(self.requests)

    def test_control_file_symlink_boundaries(self):
        path = "/v1/mirrors.json"
        parent = self.root / "alias"
        parent.symlink_to(self.root)
        self.assertEqual(
            gate.control_file(parent / "candidate", path),
            (self.site / "v1/mirrors.json").resolve(),
        )
        link = self.root / "candidate-link"
        link.symlink_to(self.site)
        with self.assertRaises(ValueError):
            gate.control_file(link, path)
        (self.site / "v1").rename(self.site / "actual")
        (self.site / "v1").symlink_to("actual")
        with self.assertRaises(ValueError):
            gate.control_file(self.site, path)

    def test_range_and_failover(self):
        status, headers, body = self.get(OBJECT)
        self.assertEqual((status, body), (200, BODY))
        self.assertEqual(headers["Content-Type"], "application/octet-stream")
        self.assertEqual(
            [p for p, _ in self.requests],
            ["/broken" + OBJECT, "/ok" + OBJECT],
        )
        with patch.dict(os.environ, ECOS_GATE_MIRROR_ORDER="cn-oss"):
            status, headers, body = self.get(OBJECT, {"Range": "bytes=10-"})
        self.assertEqual((status, body), (206, BODY[10:]))
        self.assertEqual(
            headers["Content-Range"],
            f"bytes 10-{len(BODY) - 1}/{len(BODY)}",
        )
        self.assertEqual(int(headers["Content-Length"]), len(BODY) - 10)
        self.assertEqual(len(self.requests), 3)
        sent = self.requests[-1][1]
        self.assertEqual(sent["Range"], "bytes=10-")
        self.assertEqual(sent["User-Agent"], "ecos-installer/1.0")
        self.assertEqual(sent["Accept-Encoding"], "identity")

    def test_static_upstreams_only(self):
        self.assertEqual(self.get(OBJECT, insecure=False)[0], 502)
        for url in (
            "http://localhost",
            "https://api.github.com/releases",
            "https://u@host",
            "https:///file",
        ):
            with self.assertRaises(ValueError):
                gate.StaticRedirects(True).validate(url)
        self.mirrors.append({"mirror_id": "cn-cnb", "url": self.base + "/disabled"})
        for suffix in ("/html", "/encoded", "/redirect"):
            self.config["mirrors"]["global-github"]["base_url"] = self.base + suffix
            gate.write(self.site / "v1/mirrors.json", {"payload": self.config})
            self.mirrors[1]["url"] = self.base + suffix + OBJECT
            with patch.dict(os.environ, ECOS_GATE_MIRROR_ORDER="cn-cnb,global-github"):
                self.assertEqual(self.get(OBJECT)[2], BODY)
        self.assertEqual(
            [p.removesuffix(OBJECT) for p, _ in self.requests],
            ["/html", "/ok", "/encoded", "/ok", "/redirect", "/ok"],
        )

    def test_rejected_sources_are_never_fetched(self):
        for mid in ("global-gh-pages", "cn-cnb", "unknown", "zero"):
            if mid != "unknown":
                route = self.config["mirrors"].setdefault(
                    mid,
                    {"enabled": True, "weight": 0},
                )
                route.update(
                    base_url=self.base + "/ok",
                    object_path="v1/objects/sha256/{sha256}/{name}",
                )
        self.config["regions"]["cn"]["data_plane"] += ["zero", "unknown"]
        gate.write(self.site / "v1/mirrors.json", {"payload": self.config})
        for mid in ("unknown", "global-gh-pages", "cn-cnb", "zero", "cn-oss"):
            with self.subTest(mid=mid):
                path = "/wrong" if mid == "cn-oss" else "/ok"
                self.mirrors[:] = [{"mirror_id": mid, "url": self.base + path + OBJECT}]
                self.assertEqual(self.get(OBJECT)[0], 502)
                self.assertFalse(self.requests)

    def test_https_connect_uses_checked_addresses(self):
        policy = gate.StaticRedirects(allowed_hosts={"github.com"})
        with patch.object(
            gate.socket, "getaddrinfo", return_value=[(2, 1, 6, "", ("8.8.8.8", 443))]
        ):
            req = policy.request("https://github.com/source", {})
        with patch.object(
            gate.socket, "create_connection", side_effect=OSError("offline")
        ) as connect:
            with self.assertRaisesRegex(OSError, "offline"):
                gate.static_opener(policy)(req, timeout=2)
            connect.assert_called_once_with(("8.8.8.8", 443), 2, None)

    def test_redirect_hosts_addresses_and_hops(self):
        private = {
            "127.0.0.1",
            "169.254.169.254",
            "10.0.0.1",
            "224.0.0.1",
            "[fe80::1]",
            "[::]",
        }
        policy = gate.StaticRedirects(
            allowed_hosts={"github.com", "release.openecos.com", *private}
        )
        original = Request("https://github.com/archive")

        def redirect(url, req=original):
            return policy.redirect_request(req, None, 302, "found", {}, url)

        answer = [(2, 1, 6, "", ("8.8.8.8", 443))]
        with patch.object(gate.socket, "getaddrinfo", return_value=answer) as dns:
            for host in (
                *private,
                "evil.example",
                "api.github.com",
                "u:p@github.com",
                "github.com.evil.example",
            ):
                with self.subTest(host=host), self.assertRaises(ValueError):
                    redirect(f"https://{host}/data")
            for host in (
                "objects.githubusercontent.com",
                "codeload.github.com",
                "cdn.openecos.com",
            ):
                self.assertEqual(
                    redirect(f"https://{host}/data").addresses,
                    ["8.8.8.8"],
                )
            req = original
            for hop in range(5):
                req = redirect(f"https://github.com/{hop}", req)
            with self.assertRaisesRegex(ValueError, "too many"):
                redirect("https://github.com/6", req)
            dns.return_value = answer + [(2, 1, 6, "", ("192.168.1.1", 443))]
            with self.assertRaisesRegex(ValueError, "non-public"):
                redirect("https://github.com/object")
            dns.assert_called_with("github.com", 443, type=gate.socket.SOCK_STREAM)
        policy = gate.StaticRedirects(True, {"127.0.0.1"})
        with self.assertRaisesRegex(ValueError, "downgrade"):
            redirect("http://127.0.0.1/data")


class CompatibilityTests(Fixture):
    def test_measured_contract(self):
        for record in (VERIFY, [{"pdk": "info"}, VERIFY]):
            self.assertEqual(
                gate.build_compatibility(self.snap, VERSION, record, PROBE),
                COMPAT,
            )
        self.assertEqual(len(COMPAT), 9)
        self.snap["compatibility"]["pdk_supported_profiles"] = PROFILES
        for key in ("available_ccs_packages", "detected_pdk_extensions"):
            verify = VERIFY.copy()
            del verify[key]
            self.assertEqual(
                gate.build_compatibility(self.snap, VERSION, verify, PROBE)[
                    "pdk_supported_profiles"
                ],
                PROFILES,
            )
        self.snap["pdk_profiles"] = {}
        self.assertEqual(
            gate.build_compatibility(
                self.snap,
                VERSION,
                VERIFY,
                PROBE,
            )["pdk_supported_profiles"],
            PROFILES,
        )

    def test_contract_and_verification_failures(self):
        for change in (
            {"version": "2"},
            {"commit": "b"},
            {"schema_version": 2.0},
            {"cli_protocol_version": 1},
            {"workspace_schema_version": 2},
            {"unexpected": 1},
            {"supported_pdk_profiles": []},
            {"pdk_schema": ""},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                gate.build_compatibility(self.snap, VERSION | change, VERIFY, PROBE)
        for change in ({"status": "fail"}, {"detected_pdk_profile": PROFILES[0]}):
            with self.assertRaises(ValueError):
                gate.build_compatibility(self.snap, VERSION, VERIFY | change, PROBE)

    def test_invalid_ccs_types(self):
        for field in ("available_ccs_packages", "detected_pdk_extensions"):
            for value in (None, "bad", [123], [True], {}):
                with (
                    self.subTest(field=field, value=value),
                    self.assertRaisesRegex(ValueError, field),
                ):
                    gate.build_compatibility(
                        self.snap,
                        VERSION,
                        VERIFY | {field: value},
                        PROBE,
                    )

    def test_optional_placeopt_probe(self):
        gate.validate_probe(PROBE)
        gate.validate_probe(PROBE | {"placeoptAvailable": True, "placeoptVersion": "0.1.0"})
        gate.validate_probe(PROBE | {"placeoptVersion": None})
        gate.validate_probe(PROBE | {"placeoptAvailable": True})
        for extra in (
            {"placeoptAvailable": False},
            {"placeoptAvailable": 1},
            {"placeoptVersion": ""},
            {"placeoptVersion": False},
            {"placeoptProfile": "cpu-opensta"},
        ):
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, "probe"):
                gate.validate_probe(PROBE | extra)

    def test_invalid_agent_measurements(self):
        for field in PROBE:
            incomplete = PROBE.copy()
            del incomplete[field]
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "probe"):
                gate.build_compatibility(self.snap, VERSION, VERIFY, incomplete)
        for change in (
            {"schemaVersion": True},
            {"serverName": "other"},
            {"contractMajor": 1.0},
            {"contractMajor": 2},
            {"contractDigest": "z" * 64},
            {"contractDigest": 1},
            {"backendAvailable": 1},
            {"frontendAvailable": False},
            {"cloudProxyAvailable": 0},
            {"contractDigest": "F" * 64},
            {"contractVersion": ""},
            {"agentVersion": None},
            {"serverVersion": "0.1.0"},
            {"profiles": [""]},
            {"tools": [True]},
            {"protocolVersions": "abc"},
            {"frontendOperations": None},
            {"missingCapabilities": {}},
            {"eccVersion": ""},
            {"eccFeVersion": 1},
        ):
            with (
                self.subTest(change=change),
                self.assertRaisesRegex(ValueError, "probe"),
            ):
                gate.build_compatibility(self.snap, VERSION, VERIFY, PROBE | change)

    def test_agent_ecc_version_formats(self):
        for version in ("ecc 0.8.0", "0.8.0"):
            with self.subTest(version=version):
                probe = PROBE | {"eccVersion": version}
                self.assertEqual(
                    gate.build_compatibility(self.snap, VERSION, VERIFY, probe), COMPAT
                )
        for version in (None, "ecc 0.8.1", "ecc 0.8.0 extra", "tool 0.8.0"):
            with (
                self.subTest(version=version),
                self.assertRaisesRegex(ValueError, "ECC version mismatch"),
            ):
                gate.build_compatibility(
                    self.snap, VERSION, VERIFY, PROBE | {"eccVersion": version}
                )

    def test_agent_version_sources(self):
        execute = Mock(return_value=json.dumps(PROBE).encode())
        self.assertEqual(gate.measure_agent(execute), PROBE)
        execute.assert_called_once_with(
            "ecos-agent", "probe", "--json", profile="studio", capture=True
        )
        for field in ("agentVersion", "eccVersion"):
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(ValueError, "version mismatch"),
            ):
                gate.build_compatibility(
                    self.snap,
                    VERSION,
                    VERIFY,
                    PROBE | {field: "0.2.0"},
                )
        self.snap["compatibility"]["ecos_agent_version"] = "0.2.0"
        with self.assertRaisesRegex(ValueError, "compatibility mismatch"):
            gate.build_compatibility(self.snap, VERSION, VERIFY, PROBE)


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(data) if path.suffix == ".gz" else data)


def bind_netlist(proof, side, path, workspace):
    proof[f"{side}_verilog"] = str(path.relative_to(workspace))
    proof[f"{side}_sha256"] = gate.sha256(path)
    proof[f"{side}_size_bytes"] = path.stat().st_size


def timing_paths(label):
    return {
        "schema_version": 1,
        "corner": label,
        "path_limit": 5,
        "paths": [
            {
                "path_id": f"{kind}-1",
                "analysis_type": kind,
                "path_group": "clk",
                "start_point": "a_reg/Q",
                "end_point": "b_reg/D",
                "launch_clock": "clk",
                "capture_clock": "clk",
                "check_type": kind,
                "slack_ns": 0.01,
                "arrival_ns": 0.15,
                "required_ns": 0.16 if kind == "setup" else 0.14,
                "cppr_ns": None,
                "launch_clock_network_delay_ns": 0.02,
                "capture_clock_network_delay_ns": 0.03,
                "stages": [
                    {
                        "kind": "cell",
                        "pin": "buf/Y",
                        "instance": "buf",
                        "cell": "BUF_X1",
                        "transition": "rise",
                        "incremental_delay_ns": 0.05,
                        "arrival_ns": 0.1,
                    }
                ],
            }
            for kind in ("setup", "hold")
        ],
    }


SPEF_HEADER = b"""*SPEF "IEEE 1481-1998"
*DESIGN "gcd"
*C_UNIT 1 FF
*R_UNIT 1 OHM
"""
SPEF = (
    SPEF_HEADER
    + b"""*D_NET clk 1.75
*CAP
1 clk:1 1.5
2 clk:1 data:1 0.25
*RES
1 clk:1 clk:2 2.3
*END
*D_NET data 0.25
*CAP
1 data:1 clk:1 0.25
*END
"""
)


def flow(project):
    put(project / "rtl/gcd.v", b"module gcd(); endmodule\n")
    ws = project / "gcd-gate"
    steps = [
        ("synthesis", "yosys"),
        ("pre_floorplan", "ecc"),
        ("macro_placement", "ecc"),
        ("post_floorplan", "ecc"),
        ("placement", "placeopt"),
        ("cts", "placeopt"),
        ("routing", "placeopt"),
        ("filler", "ecc"),
        ("lvs", "ecc"),
        ("drc", "ecc"),
        ("antenna_check", "ecc"),
        ("post_route_lec", "kepler_formal"),
        ("rcx", "ecc"),
        ("sta", "ecc"),
        ("power_analysis", "ecc"),
        ("emir", "ecc"),
        ("harden", "ecc"),
    ]
    records = [
        {
            "name": name,
            "tool": tool,
            "state": "Skipped" if name == "emir" else "Success",
            "directory": f"{i}-{name}",
        }
        for i, (name, tool) in enumerate(steps)
    ]
    gate.write(ws / "home/flow.json", {"steps": records})
    for suffix in ("", "_golden", "_sim"):
        put(ws / f"0-synthesis/output/gcd_synthesis{suffix}.v.gz", b"module gcd(); endmodule")
    gate.write(
        ws / "0-synthesis/feature/synthesis_stat.json",
        {"design": {"num_cells": 7, "num_cells_by_type": {"NAND2_X1": 7}}},
    )
    put(ws / "0-synthesis/log/synthesis.log", b"ABC RESULTS: NAND2_X1 cells: 7\n")
    for record in records:
        if record["tool"] != "placeopt":
            continue
        name = record["name"]
        directory = ws / record["directory"]
        put(directory / f"output/gcd_{name}.def.gz", b"DESIGN gcd ;")
        put(directory / f"output/gcd_{name}.v", b"module gcd(); endmodule")
        put(directory / "log/run.log", b"done")
    put(ws / "7-filler/output/gcd_filler.v.gz", b"// filler\nmodule gcd(); endmodule")
    gate.write(
        ws / "config/rcx_ecc.json",
        {
            "corners": [
                {"name": "TYPICAL", "temperature": [25]},
                {"name": "WORST", "temperature": [-40]},
            ]
        },
    )
    rows = []
    electrical = []
    rc_corners = []
    for corner, suffix, scale in (("TYPICAL_25C", ".spef.gz", 1), ("WORST_m40C", ".spef", 2)):
        stem = f"gcd_{corner}"
        path = ws / "12-rcx/output" / (stem + suffix)
        put(path, SPEF.replace(b"_UNIT 1 ", f"_UNIT {scale} ".encode()))
        totals = {
            "coupling_capacitance_ff": 0.5 * scale,
            "total_capacitance_ff": 2.0 * scale,
            "total_resistance_ohm": 2.3 * scale,
        }
        rc_corners.append({"rc_corner": corner, "availability": "available", **totals})
        measurements = {
            "corner": corner,
            "net_count": 2,
            "ground_capacitance_count": 1,
            "coupling_capacitance_count": 2,
            "resistance_count": 1,
            "ground_capacitance_ff": 1.5 * scale,
            **totals,
        }
        electrical.append(measurements)
        rows.append(
            {
                **measurements,
                "file": path.name,
                "stem": stem,
                "compressed": suffix.endswith(".gz"),
                "size_bytes": path.stat().st_size,
            }
        )
    worst = {
        "worst_total_capacitance_ff": 4.0,
        "worst_coupling_capacitance_ff": 1.0,
        "worst_total_resistance_ohm": 4.6,
    }
    gate.write(
        ws / "12-rcx/feature/rcx.step.json",
        {
            "rcx": {
                "electrical_summary": {"corners": electrical, **worst},
                "signoff_metrics": {
                    "coverage": {
                        "status": "pass",
                        "missing_count": 0,
                        "unparseable_count": 0,
                        "expected_count": 2,
                        "available_count": 2,
                    },
                    "rc_corners": rc_corners,
                    "parasitic_envelope": {"status": "pass", **worst},
                },
            }
        },
    )
    gate.write(
        ws / "12-rcx/feature/rcx_summary.json",
        {"schema_version": 1, "design": "gcd", "corners": rows},
    )
    gate.write(
        ws / "config/sta_ecc.json",
        {
            "liberty": [
                {"corner": "ff", "temperature": -40},
                {"corner": "ss", "temperature": 125.0},
            ],
            "signoff": [{"ff": "TYPICAL", "ss": ["WORST"]}],
        },
    )
    corners = ["ff_m40/TYPICAL", "ss_125/WORST"]
    gate.write(
        ws / "13-sta/feature/sta_published_corners.json",
        {"schema_version": 1, "corners": corners},
    )
    for label in corners:
        metrics = {"wns": 0.01, "tns": 0, "nvp": 0}
        gate.write(
            ws / "13-sta/feature" / label / "qor_summary.json",
            {
                "path_groups": [],
                "summary": {"setup": metrics | {"frequency_mhz": 100}, "hold": metrics},
            },
        )
        gate.write(ws / "13-sta/feature" / label / "timing_paths.json", timing_paths(label))
        for name in gate.STA_REPORTS:
            put(ws / "13-sta/report" / label / name, b"slack met")
    proof = {
        "status": "proven",
        "status_report": "report/status.txt",
        "golden_kind": "netlist",
    }
    for side, path in (
        ("golden", ws / "0-synthesis/output/gcd_synthesis.v.gz"),
        ("gate", ws / "7-filler/output/gcd_filler.v.gz"),
    ):
        bind_netlist(proof, side, path, ws)
    gate.write(ws / "11-post_route_lec/output/gcd_post_route_lec_result.json", proof)
    put(
        ws / "11-post_route_lec/report/status.txt",
        b"kepler-formal LEC completed with proven equivalence.\n",
    )
    gds = ws / "16-harden/output/gcd.gds"
    put(gds, b"merged-gds")
    gate.write(
        gds.with_suffix(".merge.json"),
        {
            "schema_version": 1,
            "status": "complete",
            "merged_count": 3,
            "missing_count": 0,
            "advisory": "",
            "gds_sha256": gate.sha256(gds),
        },
    )


class SiliconTests(Fixture):
    def setUp(self):
        super().setUp()
        flow(self.project)
        self.stats = self.ws / "0-synthesis/feature/synthesis_stat.json"
        self.gds = self.ws / "16-harden/output/gcd.merge.json"
        self.lec = self.ws / "11-post_route_lec/output/gcd_post_route_lec_result.json"
        self.ledger = self.ws / "home/flow.json"

        self.golden = self.ws / "0-synthesis/output/gcd_synthesis.v.gz"
        self.gate = self.ws / "7-filler/output/gcd_filler.v.gz"

    def check_lec(self):
        return gate.kepler_lec(self.lec.parents[1], self.ws, self.golden, self.gate)

    def execute(self, tool, option, command, cwd=None):
        self.assertEqual(option, "-c")
        if tool == "yosys-abc":
            self.assertEqual(command, "version")
            return
        self.assertEqual(tool, "yosys")
        script = command.read_text()
        for token in (
            "plugin -i slang",
            "plugin -i read_slang",
            " gcd.v",
            "read_slang --top gcd --compat=vcs",
            "hierarchy -check -top gcd",
            "check -assert",
            "write_verilog -noattr",
        ):
            self.assertIn(token, script)
        self.assertEqual(
            (cwd / "gcd.v").read_bytes(),
            (self.project / "rtl/gcd.v").read_bytes(),
        )
        put(cwd / "gcd_slang.v", b"module gcd(clk); endmodule")

    def verify(self):
        result = {"details": {}}
        gate.verify_stages(self.project, self.execute, result)
        return result

    def test_all_ten(self):
        details = self.verify()["details"]
        self.assertEqual(details.keys(), set(publish.GATES[:10]))
        for name in ("placement", "cts", "routing"):
            self.assertEqual(
                details[name],
                {
                    "tool": "placeopt",
                    "def": f"gcd_{name}.def.gz",
                    "netlist": f"gcd_{name}.v",
                    "log": "run.log",
                },
            )

    def test_placeopt_requires_tool_and_artifacts(self):
        gate.write(self.project / "project.json", {"design_name": "gcd"})
        for record in gate.load(self.ledger)["steps"]:
            if record["tool"] != "placeopt":
                continue
            name = record["name"]
            directory = self.ws / record["directory"]
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "requires placeopt"):
                gate.placeopt_stage(directory, name, record | {"tool": "ecc"}, self.project)
            put(directory / f"output/other_{name}.v", b"unrelated")
            for path in (f"output/gcd_{name}.def.gz", f"output/gcd_{name}.v", "log/run.log"):
                with self.subTest(name=name, path=path):
                    file = directory / path
                    saved = file.rename(directory / "saved")
                    with self.assertRaises(ValueError):
                        gate.placeopt_stage(directory, name, record, self.project)
                    saved.rename(file)

    def test_synthesis_requires_primary_netlist(self):
        self.golden.unlink()
        for suffix in ("golden", "sim"):
            sibling = self.golden.with_name(f"gcd_synthesis_{suffix}.v.gz")
            doc = gate.load(self.lec)
            bind_netlist(doc, "golden", sibling, self.ws)
            gate.write(self.lec, doc)
            with (
                self.subTest(suffix=suffix),
                self.assertRaisesRegex(ValueError, "synthesis netlist"),
            ):
                self.verify()

    def test_step_netlist_design_binding(self):
        step = self.gate.parents[1]
        other = self.gate.with_name("aaa_filler.v")
        put(other, b"module aaa(); endmodule")
        with self.assertRaisesRegex(ValueError, "expected one filler netlist"):
            gate.step_netlist(step, "filler")
        for name, content in (
            ("project.json", b'{"design_name": "gcd"}'),
            ("ecc.toml", b'[design]\nname = "gcd"\n'),
        ):
            with self.subTest(name=name):
                manifest = self.project / name
                put(manifest, content)
                self.assertEqual(gate.step_netlist(step, "filler", self.project), self.gate)
                hidden = self.gate.rename(self.gate.with_suffix(".hidden"))
                with self.assertRaisesRegex(ValueError, "missing gcd filler netlist"):
                    gate.step_netlist(step, "filler", self.project)
                hidden.rename(self.gate)
                manifest.unlink()

    def test_invalid_step_directory(self):
        path = self.ws / "home/flow.json"
        doc = gate.load(path)
        for raw in (
            None,
            "",
            ".",
            "..",
            "../escape",
            "home/../0-synthesis",
            "a\\b",
            "a\x00b",
            "missing",
        ):
            with self.subTest(directory=raw):
                doc["steps"][0]["directory"] = raw
                gate.write(path, doc)
                with self.assertRaisesRegex(ValueError, "invalid synthesis directory"):
                    self.verify()

    def test_symlinked_step_directory(self):
        synth = self.ws / "0-synthesis"
        synth.rename(self.ws / "actual-synthesis")
        synth.symlink_to("actual-synthesis")
        with self.assertRaisesRegex(ValueError, "invalid synthesis directory"):
            self.verify()

    def test_slang_custom_project(self):
        self.project = self.project.rename(self.root / "custom-project")
        gate.read_slang(self.project, self.execute)

    def test_lec_absolute_status_report(self):
        step = self.lec.parents[1]
        report = (step / "report/status.txt").rename(step / "report/proof.txt")
        put(report, b"No binary-defined difference was found.\n")
        gate.write(
            self.lec,
            gate.load(self.lec) | {"status_report": str(report.resolve())},
        )
        parent = self.root / "alias"
        parent.symlink_to(self.ws)
        self.assertEqual(
            gate.kepler_lec(
                parent / step.name,
                parent,
                self.golden,
                self.gate,
            )["report"],
            "proof.txt",
        )

    def test_lec_rejects_external_status_report(self):
        step = self.lec.parents[1]
        put(step / "report/decoy.rpt", b"proven")
        outside = self.ws / "external.txt"
        put(outside, b"No difference was found.")
        gate.write(
            self.lec,
            gate.load(self.lec) | {"status_report": str(outside.resolve())},
        )
        with self.assertRaisesRegex(ValueError, "status report"):
            self.check_lec()

    def test_lec_rejects_result_as_status_report(self):
        step = self.lec.parents[1]
        doc = gate.load(self.lec)
        gate.write(self.lec, doc | {"status_report": str(self.lec.relative_to(step))})
        with self.assertRaisesRegex(ValueError, "invalid LEC status report"):
            self.check_lec()
        gate.write(self.lec, doc | {"status_report": "report/fake.txt"})
        shutil.copyfile(self.lec, step / "report/fake.txt")
        with self.assertRaisesRegex(ValueError, "failed LEC status report"):
            self.check_lec()

    def test_lec_requires_independent_report_file(self):
        step = self.lec.parents[1]
        doc = gate.load(self.lec) | {"note": "No difference was found."}
        for name in ("report/status.JSON", "output/status.txt", "report/alias.txt"):
            gate.write(self.lec, doc | {"status_report": name})
            if name == "report/alias.txt":
                (step / name).hardlink_to(self.lec)
            else:
                put(step / name, b"No difference was found.")
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(ValueError, "invalid LEC status report"),
            ):
                self.check_lec()

    def test_lec_rejects_decoy_proof(self):
        step = self.lec.parents[1]
        report = step / "report/status.txt"
        put(step / "report/other.txt", b"proven")
        put(report, b"\n  No difference was found.  \n")
        self.check_lec()
        for text in (
            b"",
            b"did not prove equivalence",
            b"proven",
            b"No difference was found.\nnot proven",
            b"No difference was found.\nA binary-defined difference was found",
            b"kepler-formal LEC failed without proven equivalence.",
            b"kepler-formal SEC of the RTL and the netlist completed with proven equivalence.",
            b"No difference was found.\nCircuits are DIFFERENT\n",
            b'{"status": "proven", "note": "No difference was found."}',
            b"{\nNo difference was found.\n}",
            b"No difference was found.\nERROR: timeout",
            b"Expected: No difference was found.",
        ):
            put(report, text)
            with (
                self.subTest(text=text),
                self.assertRaisesRegex(ValueError, "status report"),
            ):
                self.check_lec()
        report.unlink()
        report.symlink_to("other.txt")
        with self.assertRaisesRegex(ValueError, "status report"):
            self.check_lec()
        doc = gate.load(self.lec)
        del doc["status_report"]
        gate.write(self.lec, doc)
        with self.assertRaisesRegex(ValueError, "status report"):
            self.check_lec()

    def test_lec_equiv_status(self):
        step = self.lec.parents[1]
        path = step / "report/equiv_status.rpt"
        gate.write(self.lec, gate.load(self.lec) | {"equiv_status": "report/equiv_status.rpt"})
        self.check_lec()
        for verdict in (
            "Circuits are EQUIVALENT",
            "Circuits are identical.",
            "[2026-12-25 23:09:24.489] [miter_logger] [info] Circuits are IDENTICAL",
        ):
            path.write_text(verdict)
            self.check_lec()
        for text in (
            "Circuits are EQUIVALENT\nCircuits are DIFFERENT",
            "not equivalent\nCircuits are identical",
            "unknown",
            '{"note": "Circuits are EQUIVALENT"}',
        ):
            path.write_text(text)
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.check_lec()
        path.unlink()
        outside = self.ws / "external.txt"
        outside.write_text("Circuits are EQUIVALENT")
        path.symlink_to(outside)
        with self.assertRaises(ValueError):
            self.check_lec()

    def test_lec_rejects_contradictory_reports(self):
        step = self.lec.parents[1]
        doc = gate.load(self.lec) | {"equiv_status": "report/equiv_status.rpt"}
        gate.write(self.lec, doc)
        for field, proof in (
            ("status_report", "No difference was found."),
            ("equiv_status", "Circuits are IDENTICAL"),
        ):
            path = step / doc[field]
            path.write_text(proof)
            self.check_lec()
            for marker in (
                "Circuits are NOT IDENTICAL",
                "Circuits are DIFFERENT",
                "not identical",
                "not equivalent",
                "Partially proved",
                "PARTIALLY_PROVED",
                "Verification: PartiallyProved",
                "Verification: Inconclusive",
                "SAT solver finished:  UNKNOWN",
                "resource limit reached",
                "before completing max_k",
            ):
                path.write_text(f"{proof}\n{marker}\n")
                with (
                    self.subTest(field=field, marker=marker),
                    self.assertRaisesRegex(ValueError, "failed LEC status report"),
                ):
                    self.check_lec()
            path.write_text(proof)

    def test_lec_rejects_json_containers(self):
        path = self.lec.parents[1] / "report/status.txt"
        for value in ({"status": "proven"}, ["No difference was found."]):
            path.write_text(json.dumps(value))
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(ValueError, "status report: JSON"),
            ):
                self.check_lec()

    def test_lec_netlist_identities(self):
        doc = gate.load(self.lec)
        for side in ("golden", "gate"):
            key = side + "_verilog"
            path = self.ws / doc[key]
            outside = self.root / path.name
            shutil.copyfile(path, outside)
            gate.write(self.lec, doc | {key: str(path)})
            self.check_lec()
            for change in (
                {key: ""},
                {key: "missing"},
                {key: str(outside)},
                {side + "_size_bytes": 1},
                {side + "_sha256": "a" * 64},
                {"golden_kind": "rtl"},
            ):
                gate.write(self.lec, doc | change)
                with self.subTest(change=change), self.assertRaises(ValueError):
                    self.check_lec()
            gate.write(self.lec, doc)
            put(path, b"wrong netlist")
            with self.assertRaisesRegex(ValueError, "netlist mismatch"):
                self.check_lec()
            shutil.copyfile(outside, path)

    def test_lec_ambiguous_result(self):
        shutil.copyfile(self.lec, self.lec.with_name("another_result.json"))
        with self.assertRaisesRegex(ValueError, "one LEC result"):
            self.verify()

    def test_lec_unrelated_inputs(self):
        doc = gate.load(self.lec)
        for side, source in (("golden", self.golden), ("gate", self.gate)):
            unrelated = self.ws / f"unrelated_{side}.v"
            put(unrelated, gzip.decompress(source.read_bytes()))
            doc[side + "_verilog"] = str(unrelated)
            doc[side + "_sha256"] = gate.sha256(unrelated)
            doc[side + "_size_bytes"] = unrelated.stat().st_size
        gate.write(self.lec, doc)
        with self.assertRaisesRegex(ValueError, "golden netlist mismatch"):
            self.verify()

    def test_lec_generations(self):
        doc = gate.load(self.lec)
        for side, source in (("golden", self.golden), ("gate", self.gate)):
            generation = source.parents[1] / ".generations/attempt/output" / source.name
            generation.parent.mkdir(parents=True)
            shutil.copyfile(source, generation)
            doc[side + "_verilog"] = str(generation)
            gate.write(self.lec, doc)
            self.check_lec()
            data = bytearray(source.read_bytes())
            data[4] ^= 1  # Change gzip mtime without altering size or payload.
            source.write_bytes(data)
            with (
                self.subTest(side=side),
                self.assertRaisesRegex(ValueError, "netlist mismatch"),
            ):
                self.check_lec()
            shutil.copyfile(generation, source)
        self.verify()

    def test_lec_explicit_golden_and_checker(self):
        records = gate.load(self.ledger)["steps"]
        explicit = self.golden.parents[1] / ".generations/run/output/gcd_synthesis.v.gz"
        explicit.parent.mkdir(parents=True)
        shutil.copyfile(self.golden, explicit)
        records[11]["info"] = {"golden_verilog": str(explicit.relative_to(self.ws))}
        records.insert(11, {"name": "lec@filler", "state": "Success"})
        gate.write(self.ledger, {"steps": records})
        self.verify()
        shutil.rmtree(self.root / "slang")
        put(explicit, b"changed generation")
        with self.assertRaisesRegex(ValueError, "declared LEC golden"):
            self.verify()

    def test_lec_rejects_unrelated_explicit_golden(self):
        records = gate.load(self.ledger)["steps"]
        explicit = self.ws / "reference.v.gz"
        shutil.copyfile(self.golden, explicit)
        records[11]["info"] = {"golden_verilog": explicit.name}
        gate.write(self.ledger, {"steps": records})
        gate.write(self.lec, gate.load(self.lec) | {"golden_verilog": explicit.name})
        with self.assertRaisesRegex(ValueError, "declared LEC golden"):
            self.verify()

    def test_lec_rejects_filler_against_itself(self):
        doc = gate.load(self.lec)
        bind_netlist(doc, "golden", self.gate, self.ws)
        gate.write(self.lec, doc)
        records = gate.load(self.ledger)["steps"]
        records[11]["info"] = {"golden_verilog": doc["gate_verilog"]}
        gate.write(self.ledger, {"steps": records})
        with self.assertRaisesRegex(ValueError, "declared LEC golden"):
            self.verify()
        with self.assertRaisesRegex(ValueError, "self-comparison"):
            gate.kepler_lec(self.lec.parents[1], self.ws, self.gate, self.gate)

    def test_lec_requires_distinct_steps_and_files(self):
        doc = gate.load(self.lec)
        same_step = self.golden.with_name("second.v.gz")
        shutil.copyfile(self.gate, same_step)
        bind_netlist(doc, "gate", same_step, self.ws)
        gate.write(self.lec, doc)
        with self.assertRaisesRegex(ValueError, "step directories"):
            gate.kepler_lec(self.lec.parents[1], self.ws, self.golden, same_step)

        self.gate.unlink()
        self.gate.hardlink_to(self.golden)
        bind_netlist(doc, "gate", self.gate, self.ws)
        gate.write(self.lec, doc)
        with self.assertRaisesRegex(ValueError, "self-comparison"):
            self.check_lec()

    def test_lec_routing_fallback(self):
        records = gate.load(self.ledger)["steps"]
        records = [record for record in records if record["name"] != "filler"]
        gate.write(self.ledger, {"steps": records})
        routing = self.ws / "6-routing/output/gcd_routing.v"
        put(routing, b"// routed\nmodule gcd(); endmodule")
        doc = gate.load(self.lec)
        bind_netlist(doc, "gate", routing, self.ws)
        gate.write(self.lec, doc)
        self.verify()
        shutil.rmtree(self.root / "slang")
        bind_netlist(doc, "gate", self.golden, self.ws)
        gate.write(self.lec, doc)
        with self.assertRaisesRegex(ValueError, "gate netlist mismatch"):
            self.verify()

    def test_lec_input_step_priority(self):
        records = gate.load(self.ledger)["steps"]
        steps = {record["name"]: record for record in records}
        self.assertEqual(gate.lec_input_step(steps, {}), "filler")
        for name in ("routing", "filler"):
            self.assertEqual(gate.lec_input_step(steps, {"input_step": name}), name)
        steps["routing"] = steps.pop("routing")
        for name in (
            None,
            "",
            "placement",
            "cts",
            "routing",
            "synthesis",
            "unknown",
            "sta",
            "post_route_lec",
        ):
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(ValueError, "input step"),
            ):
                gate.lec_input_step(steps, {"input_step": name})
        with self.assertRaisesRegex(ValueError, "missing upstream"):
            gate.lec_input_step({"synthesis": {}, "post_route_lec": {}}, {})
        records[11]["info"] = {"input_step": "routing"}
        gate.write(self.ledger, {"steps": records})
        doc = gate.load(self.lec)
        bind_netlist(doc, "gate", self.ws / "6-routing/output/gcd_routing.v", self.ws)
        gate.write(self.lec, doc)
        self.verify()

    def test_canonical_flow_order_enforced(self):
        records = gate.load(self.ledger)["steps"]
        reordered = list(records)
        reordered[4], reordered[5] = reordered[5], reordered[4]
        gate.write(self.ledger, {"steps": reordered})
        with self.assertRaisesRegex(ValueError, "out-of-order"):
            self.verify()
        gate.write(self.ledger, {"steps": records})
        bad_emir = [dict(r, state="Failed") if r["name"] == "emir" else r for r in records]
        gate.write(self.ledger, {"steps": bad_emir})
        with self.assertRaisesRegex(ValueError, "emir state"):
            self.verify()
        gate.write(self.ledger, {"steps": records})
        routing_def = self.ws / "6-routing/output/gcd_routing.def.gz"
        other_def = routing_def.with_name("other_routing.def.gz")
        routing_def.rename(other_def)
        try:
            with self.assertRaisesRegex(ValueError, "DEF and netlist design mismatch"):
                self.verify()
        finally:
            other_def.rename(routing_def)

    def test_lec_upstream_must_succeed(self):
        path = self.ws / "home/flow.json"
        doc = gate.load(path)
        doc["steps"][7]["state"] = "Failed"
        gate.write(path, doc)
        with self.assertRaisesRegex(ValueError, "filler state"):
            self.verify()

    def test_sta_corner_contract(self):
        step = self.ws / "13-sta"
        path = step / "feature/sta_published_corners.json"
        doc = gate.load(path)
        for corners in (
            [None],
            ["ff"],
            ["a/b/c"],
            ["../a"],
            ["a/"],
            ["a/\\b"],
            ["a/b\x00"],
            doc["corners"] * 2,
            doc["corners"][:1],
        ):
            gate.write(path, doc | {"corners": corners})
            with self.subTest(corners=corners), self.assertRaises(ValueError):
                gate.sta(step)
        gate.write(path, doc)
        gate.write(step / "feature/ss_125/WORST/qor_summary.json", [])
        with self.assertRaisesRegex(ValueError, "STA QoR"):
            gate.sta(step)

    def test_sta_structured_qor(self):
        step = self.ws / "13-sta"
        path = step / "feature/ss_125/WORST/qor_summary.json"
        doc = gate.load(path)
        setup = doc["summary"]["setup"]

        def with_setup(metrics):
            return doc | {"summary": doc["summary"] | {"setup": metrics}}

        without_frequency = setup.copy()
        del without_frequency["frequency_mhz"]
        for metrics in (
            setup,
            setup | {"frequency_mhz": 125.5},
            setup | {"frequency_mhz": 10**309},
            setup | {"frequency_mhz": None},  # Cross-clock or IO worst setup path.
            without_frequency,
        ):
            with self.subTest(setup=metrics):
                gate.write(path, with_setup(metrics))
                self.assertEqual(gate.sta(step)["corners"], 2)

        for frequency in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(frequency=frequency):
                data = with_setup(setup | {"frequency_mhz": frequency})
                self.assertFalse(gate.valid_sta_qor(data))

        for data in (
            {},
            {"summary": doc["summary"]},
            doc | {"summary": {"setup": setup}},
            *(
                with_setup(setup | change)
                for change in (
                    {"frequency_mhz": 0},
                    {"frequency_mhz": -1},
                    {"frequency_mhz": -(10**309)},
                    {"frequency_mhz": "bad"},
                    {"frequency_mhz": True},
                    {"frequency_mhz": False},
                    {"frequency_mhz": {}},
                    {"wns": True},
                    {"tns": "0"},
                    {"nvp": 0.1},
                    {"nvp": -1},
                )
            ),
        ):
            gate.write(path, data)
            with self.subTest(data=data), self.assertRaisesRegex(ValueError, "STA QoR"):
                gate.sta(step)
        gate.write(path, doc)
        gate.write(path.with_name("timing_paths.json"), [])
        with self.assertRaisesRegex(ValueError, "timing paths"):
            gate.sta(step)

    def test_sta_timing_paths(self):
        step = self.ws / "13-sta"
        path = step / "feature/ss_125/WORST/timing_paths.json"
        doc = gate.load(path)
        setup, hold = doc["paths"]
        stage = hold["stages"][0]
        for data in (
            {},
            doc | {"corner": "ff_m40/TYPICAL"},
            doc | {"schema_version": True},
            doc | {"path_limit": -1},
            doc | {"path_limit": False},
            doc | {"paths": {}},
            doc | {"paths": [None]},
            *(
                doc | {"paths": [setup, hold | change]}
                for change in (
                    {"path_id": setup["path_id"]},
                    {"analysis_type": "max"},
                    {"check_type": ""},
                    {"slack_ns": None},
                    {"slack_ns": float("nan")},
                    {"slack_ns": True},
                    {"required_ns": "0.1"},
                    {"cppr_ns": False},
                    {"stages": {}},
                    {"stages": [None]},
                    {"stages": [stage | {"cell": None}]},
                    {"stages": [stage | {"incremental_delay_ns": True}]},
                )
            ),
        ):
            path.write_text(json.dumps(data))
            with self.subTest(data=data), self.assertRaises(ValueError):
                gate.sta(step)

    def test_sta_corner_naming(self):
        self.assertEqual(
            gate.configured_sta_corners(
                {
                    "liberty": [{"corner": "a/b", "temperature": -23.5}],
                    "signoff": [{"a/b": ["..", "rc x"]}],
                }
            ),
            {"a_b_m23p5/__", "a_b_m23p5/rc_x"},
        )
        for kind, step in (("sta", "13-sta"), ("rcx", "12-rcx")):
            gate.write(self.ws / f"config/{kind}_ecc.json", {})
            with self.assertRaisesRegex(ValueError, "no configured"):
                getattr(gate, kind)(self.ws / step)

    def test_rcx_strict_json_and_gzip(self):
        step = self.ws / "12-rcx"
        summary = step / "feature/rcx_summary.json"
        raw = summary.read_bytes()
        for extra in (b'"schema_version": 1,', b'"value": NaN,'):
            summary.write_bytes(b"{" + extra + raw[1:])
            with self.assertRaisesRegex(ValueError, "JSON"):
                gate.rcx(step)
        summary.write_bytes(raw)
        path = step / "output/gcd_TYPICAL_25C.spef.gz"
        path.write_bytes(path.read_bytes()[:-8] + b"\x00" * 8)
        with self.assertRaises(gzip.BadGzipFile):
            gate.rcx(step)

    def test_rcx_requires_electrical_data_and_gcd(self):
        step = self.ws / "12-rcx"
        summary = step / "feature/rcx_summary.json"
        doc = gate.load(summary)
        path = step / "output/gcd_TYPICAL_25C.spef.gz"
        for with_summary in (True, False):
            if not with_summary:
                summary.unlink()
            for bad in (
                b"*SPEF fake\n*DESIGN other\n",
                SPEF.replace(b'"gcd"', b"other"),
                SPEF_HEADER,
                SPEF_HEADER + b"*D_NET clk 0\n*END\n",
                SPEF_HEADER + b"*D_NET clk 0\n*RES\n1 a b 1\n*END\n",
                SPEF_HEADER + b"*D_NET clk 1\n*CAP\n1 a 1\n*END\n",
                SPEF.replace(b"*C_UNIT 1 FF\n", b""),
                SPEF.replace(b"1 FF", b"0 FF"),
                SPEF.replace(b"1 OHM", b"1 KHZ"),
                SPEF.replace(b"1 OHM", b"inf OHM"),
                SPEF.replace(b"clk 1.75", b"clk -1"),
                SPEF.replace(b"1 clk:1 1.5", b"1 clk:1"),
                SPEF.replace(b"1.5", b"NaN"),
                SPEF.replace(b"2.3", b"-2.3"),
                SPEF.replace(b"2.3", b"2.3 extra"),
                SPEF.removesuffix(b"*END\n"),
            ):
                put(path, bad)
                if with_summary:
                    doc["corners"][0]["size_bytes"] = path.stat().st_size
                    gate.write(summary, doc)
                with (
                    self.subTest(data=bad, summary=with_summary),
                    self.assertRaises(ValueError),
                ):
                    gate.rcx(step)

    def test_rcx_requires_positive_capacitance_and_resistance(self):
        path = self.ws / "12-rcx/output/gcd_WORST_m40C.spef"
        for cap, res in ((0.0, 0.0), (0.0, 1.0), (1.0, 0.0)):
            net = f"*D_NET clk {cap}\n*CAP\n1 a {cap}\n*RES\n1 a b {res}\n*END\n"
            put(path, SPEF_HEADER + net.encode())
            with (
                self.subTest(cap=cap, res=res),
                self.assertRaisesRegex(ValueError, "SPEF electrical data"),
            ):
                gate.check_spef(path, "gcd")

    def test_rcx_requires_summary_or_step(self):
        step = self.ws / "12-rcx"
        path = step / "feature/rcx.step.json"
        path.unlink()
        self.assertTrue(gate.rcx(step)["summary_verified"])
        (step / "feature/rcx_summary.json").unlink()
        with self.assertRaisesRegex(ValueError, "missing RCX step metrics"):
            gate.rcx(step)
        for doc in ({}, {"rcx": {}}):
            gate.write(path, doc)
            with self.subTest(doc=doc), self.assertRaises(ValueError):
                gate.rcx(step)

    def test_rcx_requires_complete_step_metrics(self):
        step = self.ws / "12-rcx"
        path = step / "feature/rcx.step.json"
        summary = step / "feature/rcx_summary.json"
        doc = gate.load(path)
        facts = doc["rcx"]
        electrical = facts["electrical_summary"]
        metrics = facts["signoff_metrics"]
        coverage = metrics["coverage"]
        for has_summary in (True, False):
            if not has_summary:
                summary.unlink()
            for section, key in (
                (facts, "electrical_summary"),
                (facts, "signoff_metrics"),
                (electrical, "corners"),
                (electrical, "worst_total_resistance_ohm"),
                (metrics, "rc_corners"),
                (metrics, "coverage"),
                (metrics, "parasitic_envelope"),
                (coverage, "missing_count"),
                (coverage, "unparseable_count"),
                (coverage, "expected_count"),
                (coverage, "available_count"),
            ):
                value = section.pop(key)
                gate.write(path, doc)
                section[key] = value
                with self.subTest(summary=has_summary, key=key), self.assertRaises(ValueError):
                    gate.rcx(step)

    def test_rcx_rejects_swapped_corners_without_summary(self):
        step = self.ws / "12-rcx"
        (step / "feature/rcx_summary.json").unlink()
        typical = step / "output/gcd_TYPICAL_25C.spef.gz"
        worst = step / "output/gcd_WORST_m40C.spef"
        original = gzip.decompress(typical.read_bytes())
        put(typical, worst.read_bytes())
        put(worst, original)
        path = step / "feature/rcx.step.json"
        with self.assertRaisesRegex(ValueError, "RCX electrical mismatch"):
            gate.rcx(step)
        metrics = gate.load(path)["rcx"]["signoff_metrics"]
        del metrics["rc_corners"]
        gate.write(path, {"rcx": {"signoff_metrics": metrics}})
        with self.assertRaises(ValueError):
            gate.rcx(step)

    def test_rcx_step_measurement_mismatches(self):
        step = self.ws / "12-rcx"
        path = step / "feature/rcx.step.json"
        facts = gate.load(path)["rcx"]
        electrical = facts["electrical_summary"]
        metrics = facts["signoff_metrics"]
        first, second = electrical["corners"]
        typical, worst = metrics["rc_corners"]
        envelope = metrics["parasitic_envelope"]
        for change in (
            {"corners": [first, first]},
            {"corners": [first]},
            {"corners": [first, second | {"resistance_count": True}]},
            {"corners": [first | {"net_count": 3}, second]},
            {"corners": [first | {"ground_capacitance_ff": 1.51}, second]},
            {"worst_total_capacitance_ff": 2.0},
            {"worst_coupling_capacitance_ff": 0.5},
            {"worst_total_resistance_ohm": 2.3},
        ):
            gate.write(path, {"rcx": facts | {"electrical_summary": electrical | change}})
            with self.subTest(change=change), self.assertRaises(ValueError):
                gate.rcx(step)
        for change in (
            {"rc_corners": [typical, typical]},
            {"rc_corners": [worst]},
            {"rc_corners": [typical | {"availability": "missing"}, worst]},
            {"rc_corners": [typical, worst | {"total_resistance_ohm": 4.61}]},
            {"parasitic_envelope": envelope | {"status": "fail"}},
            {"parasitic_envelope": envelope | {"worst_total_capacitance_ff": 4.1}},
            {"parasitic_envelope": envelope | {"worst_coupling_capacitance_ff": True}},
            {"parasitic_envelope": envelope | {"worst_total_resistance_ohm": 4.5}},
        ):
            gate.write(path, {"rcx": facts | {"signoff_metrics": metrics | change}})
            with self.subTest(change=change), self.assertRaises(ValueError):
                gate.rcx(step)

    def test_rcx_reconciles_failure_records_and_corner_counts(self):
        step = self.ws / "12-rcx"
        path = step / "feature/rcx.step.json"
        doc = gate.load(path)
        facts = doc["rcx"]
        electrical = facts["electrical_summary"]
        coverage = facts["signoff_metrics"]["coverage"]
        cases = (
            (coverage, "missing_corners", [], ["TYPICAL_25C"]),
            (coverage, "unparseable_corners", [], ["TYPICAL_25C"]),
            (electrical, "parse_failures", [], [{"corner": "TYPICAL_25C"}]),
            (electrical, "parsed_corner_count", 2, 0),
            (facts, "expected_corner_count", 2, 1),
            (facts, "spef_file_count", 2, 3),
        )
        for source, field, valid, invalid in cases:
            source[field] = valid
        gate.write(path, doc)
        gate.rcx(step)
        for source, field, valid, invalid in cases:
            for value in (invalid, {} if valid == [] else 2.0):
                source[field] = value
                gate.write(path, doc)
                with (
                    self.subTest(field=field, value=value),
                    self.assertRaisesRegex(ValueError, f"invalid RCX {field}"),
                ):
                    gate.rcx(step)
            source[field] = valid

    def test_rcx_scaled_units(self):
        step = self.ws / "12-rcx"
        path = step / "output/gcd_WORST_m40C.spef"
        put(path, SPEF.replace(b"1 FF", b"0.002 PF").replace(b"1 OHM", b"0.002 KOHM"))
        summary = step / "feature/rcx_summary.json"
        doc = gate.load(summary)
        doc["corners"][1]["size_bytes"] = path.stat().st_size
        gate.write(summary, doc)
        self.assertTrue(gate.rcx(step)["summary_verified"])

    def test_rcx_summary_and_file_set(self):
        step = self.ws / "12-rcx"
        summary = step / "feature/rcx_summary.json"
        doc = gate.load(summary)
        self.assertTrue(gate.rcx(step)["summary_verified"])
        for change in (
            {"size_bytes": 1},
            {"compressed": 1},
            {"stem": "wrong"},
            {"file": "../x.spef"},
            {"net_count": True},
            {"net_count": 3},
            {"resistance_count": 2},
            {"ground_capacitance_count": 2},
            {"coupling_capacitance_count": 1},
            {"ground_capacitance_ff": 2, "total_capacitance_ff": 2.5},
            {"total_resistance_ohm": 2.31},
            {"resistance_count": -1},
            {"total_capacitance_ff": 3},
            {"total_resistance_ohm": -1},
        ):
            gate.write(
                summary,
                doc | {"corners": [doc["corners"][0] | change, doc["corners"][1]]},
            )
            with self.subTest(change=change), self.assertRaises(ValueError):
                gate.rcx(step)
        gate.write(summary, doc)
        extra = step / "output/extra.spef"
        put(extra, b"unlisted")
        with self.assertRaisesRegex(ValueError, "set mismatch"):
            gate.rcx(step)
        extra.unlink()
        path = step / "output/gcd_WORST_m40C.spef"
        original = path.read_bytes()
        path.unlink()
        with self.assertRaisesRegex(ValueError, "set mismatch"):
            gate.rcx(step)
        summary.unlink()
        with self.assertRaisesRegex(ValueError, "set mismatch"):
            gate.rcx(step)
        path.write_bytes(original)
        self.assertFalse(gate.rcx(step)["summary_verified"])
        for file in (step / "output").iterdir():
            data = file.read_bytes()
            file.unlink()
            with self.assertRaisesRegex(ValueError, "set mismatch"):
                gate.rcx(step)
            for bad in (b"not SPEF", b"*SPEF fake", b"*DESIGN_FLOW fake"):
                put(file, bad)
                with self.assertRaisesRegex(ValueError, "SPEF headers"):
                    gate.rcx(step)
            file.write_bytes(data)
        put(step / "output/gcd_TYPICAL_25C.spef", b"duplicate")
        with self.assertRaisesRegex(ValueError, "invalid SPEF"):
            gate.rcx(step)

    def test_rcx_signoff_metrics(self):
        step = self.ws / "12-rcx"
        path = step / "feature/rcx.step.json"
        doc = gate.load(path)
        metrics = doc["rcx"]["signoff_metrics"]
        coverage = metrics["coverage"]
        for change in (
            {"status": "fail"},
            {"missing_count": 1},
            {"unparseable_count": 1},
            {"expected_count": 1},
            {"available_count": 1},
        ):
            metrics["coverage"] = coverage | change
            gate.write(path, doc)
            with self.subTest(change=change), self.assertRaises(ValueError):
                gate.rcx(step)

    def test_missing_stage_artifacts(self):
        for path in (
            "0-synthesis/output/gcd_synthesis.v.gz",
            "0-synthesis/log/synthesis.log",
            "4-placement/output/gcd_placement.def.gz",
            "5-cts/output/gcd_cts.v",
            "6-routing/log/run.log",
            "12-rcx/output/gcd_TYPICAL_25C.spef.gz",
            "13-sta/feature/sta_published_corners.json",
            "13-sta/feature/ss_125/WORST/qor_summary.json",
            "7-filler/output/gcd_filler.v.gz",
            "config/rcx_ecc.json",
            "config/sta_ecc.json",
            "13-sta/feature/ss_125/WORST/timing_paths.json",
            *(
                f"13-sta/report/ss_125/WORST/{name}.rpt"
                for name in (
                    "qor_summary",
                    "timing_max_in2out",
                    "timing_max_in2reg",
                    "timing_max_reg2out",
                    "timing_max_reg2reg",
                )
            ),
            "11-post_route_lec/report/status.txt",
            "16-harden/output/gcd.gds",
        ):
            with self.subTest(path=path):
                file = self.ws / path
                data = file.read_bytes()
                file.unlink()
                with self.assertRaises((ValueError, FileNotFoundError)):
                    self.verify()
                file.write_bytes(data)
                shutil.rmtree(self.root / "slang", ignore_errors=True)

    def test_invalid_gzip_and_unmapped_cells(self):
        synth = self.ws / "0-synthesis"
        netlist = synth / "output/gcd_synthesis.v.gz"
        put(netlist, b"")
        with self.assertRaises(ValueError):
            gate.synthesis(synth)
        netlist.write_bytes(gzip.compress(b"truncated")[:-4])
        with self.assertRaises(EOFError):
            gate.synthesis(synth)
        put(netlist, b"module gcd(); endmodule")
        gate.write(self.stats, {"design": {"num_cells": 0}})
        with self.assertRaises(ValueError):
            gate.synthesis(synth)
        gate.write(
            self.stats,
            {"modules": {"gcd": {"num_cells": 1, "num_cells_by_type": {"$_AND_": 1}}}},
        )
        self.assertEqual(gate.synthesis(synth)["num_cells"], 1)
        with self.assertRaisesRegex(ValueError, "mapped"):
            gate.abc(synth, Mock())

    def test_slang_requires_generated_module(self):
        def wrong_module(*args, cwd):
            put(cwd / "gcd_slang.v", b"module unrelated(); endmodule")

        with self.assertRaisesRegex(ValueError, "read_slang"):
            gate.read_slang(self.project, wrong_module)

    def test_incomplete_step_or_proof(self):
        path = self.ws / "home/flow.json"
        doc = gate.load(path)
        doc["steps"][11]["state"] = "incomplete"
        gate.write(path, doc)
        with self.assertRaisesRegex(ValueError, "post_route_lec"):
            self.verify()
        proof = gate.load(self.lec)
        for change in (
            {"status": "incomplete"},
            {"golden_sha256": "bad"},
            {"gate_size_bytes": 0},
        ):
            gate.write(self.lec, proof | change)
            with self.assertRaises(ValueError):
                self.check_lec()

    def test_incomplete_merge_or_wrong_bytes(self):
        doc = gate.load(self.gds)
        for change in (
            {"status": "partial"},
            {"missing_count": 1},
            {"merged_count": True},
            {"advisory": "incomplete"},
            {"gds_sha256": "0" * 64},
        ):
            gate.write(self.gds, doc | change)
            with self.assertRaises(ValueError):
                gate.harden_gds_merge(self.gds.parents[1])


def library(path, *flags):
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "cc",
            "-shared",
            "-fPIC",
            "-nostdlib",
            "-x",
            "c",
            "-",
            "-x",
            "none",
            "-o",
            path,
            *flags,
        ],
        input=b"int fixture(void) {return 0;}",
        check=True,
    )


OPENSTA_UPSTREAM = "https://github.com/zhaoxueyan1/OpenSTA"
GPL3 = (
    b"GNU GENERAL PUBLIC LICENSE\n"
    b"Version 3, 29 June 2007\n"
    b"Copyright (C) 2007 Free Software Foundation, Inc.\n"
    b"TERMS AND CONDITIONS\n"
)


def placeopt_tree(tree):
    binary = tree / "bin/ecc-placeopt"
    binary.parent.mkdir(parents=True)
    shutil.copy("/usr/bin/true", binary)
    share = tree / "share/ecc-placeopt"
    gate.write(
        share / "build-manifest.json",
        {
            "schema_version": 1,
            "version": "0.1.0",
            "profile": "cpu-opensta",
            "opensta_linked": True,
            "timing_backend_capabilities": ["opensta", "ista_inc"],
            "elf_relpath": "bin/ecc-placeopt",
            "elf_sha256": gate.sha256(binary),
            "placeopt_commit": "a" * 40,
            "ecc_tools_commit": "b" * 40,
            "opensta_commit": "c" * 40,
        },
    )
    put(share / "licenses/LICENSE.opensta", GPL3)
    put(share / "licenses/NOTICE", b"OpenSTA is linked under GPL-3.0-or-later.\n")


def opensta_archive(
    license_text=GPL3,
    source=b"int sta();",
    source_name="src/Sta.hh",
    cmake=b"project(OpenSTA)\n",
    extra=None,
):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as tar:
        entries = [("COPYING", license_text), (source_name, source)]
        if cmake is not None:
            entries.append(("CMakeLists.txt", cmake))
        for name, data in entries:
            entry = tarfile.TarInfo(f"OpenSTA/{name}")
            entry.size = len(data)
            tar.addfile(entry, io.BytesIO(data))
        if extra:
            tar.addfile(extra)
    return stream.getvalue()


class PlaceOptAuditTests(Fixture):
    def setUp(self):
        super().setUp()
        self.tree = self.root / "placeopt"
        placeopt_tree(self.tree)
        self.share = self.tree / "share/ecc-placeopt"
        self.manifest = self.share / "build-manifest.json"
        self.component = self.snap["components"]["ecc-placeopt"]
        self.url = "http://127.0.0.1/opensta.tar.gz"
        self.policy = gate.StaticRedirects(True, {"127.0.0.1"})

    def audit(self, verified=True, **kwargs):
        return gate.placeopt_opensta_gpl_audit(
            self.tree, self.component, verified, self.report, **kwargs
        )

    def test_submodule_provenance_and_license(self):
        audit = self.audit(version_line="ecc-placeopt 0.1.0 (cpu-opensta)")
        self.assertEqual(audit["source_binding"], "ecc_tools_submodule")
        self.assertFalse(audit["source_verified"])
        self.assertNotIn("retained_archive", audit)
        self.assertEqual(audit["opensta_upstream"], OPENSTA_UPSTREAM)
        self.assertEqual(audit["elf"][0]["sha256"], gate.sha256(self.tree / "bin/ecc-placeopt"))
        licenses = self.report / "licenses"
        self.assertEqual(gate.load(licenses / "placeopt-opensta-gpl-audit.json"), audit)
        self.assertEqual(gate.load(self.report / "sources/placeopt-opensta-source.json"), audit)
        self.assertEqual((licenses / "ecc-placeopt-opensta-LICENSE.txt").read_bytes(), GPL3)
        if Path("/usr/share/common-licenses/GPL-3").exists():
            self.assertTrue((licenses / "GPL-3.0.txt").stat().st_size)
        notice = (licenses / "placeopt-opensta-GPL-3.0-or-later-notice.txt").read_text()
        for name in ("placeopt", "ecc_tools", "opensta"):
            commit = name + "_commit"
            self.assertEqual(audit[commit], gate.load(self.manifest)[commit])
            self.assertIn(audit[commit], notice)
            self.assertIn(audit[name + "_upstream"], notice)
        manifest = gate.load(self.manifest)
        del manifest["opensta_commit"]
        gate.write(self.manifest, manifest)
        self.assertEqual(self.audit()["opensta_commit"], "NOASSERTION")

    def test_unverified_stages_license_and_version(self):
        for value in (False, 1, None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "verified"):
                self.audit(value)
        for line in ("ecc-placeopt 0.2.0", "ecc-placeopt ", "other 0.1.0"):
            with self.subTest(line=line), self.assertRaisesRegex(ValueError, "version mismatch"):
                self.audit(version_line=line)
        for bad_license in ("MIT", "GPL-3.0-only", "LicenseRef-GPL-3.0-or-later"):
            self.component["license"] = bad_license
            with self.subTest(license=bad_license), self.assertRaisesRegex(ValueError, "GPL"):
                self.audit()
        self.component["license"] = "GPL-3.0-or-later"
        self.component["version"] = "0.1.1-nightly.20261231"
        self.assertEqual(self.audit()["version"], "0.1.0")
        self.component["commit"] = "9" * 40
        with self.assertRaisesRegex(ValueError, "commit mismatch"):
            self.audit()
        self.component["commit"] = "a" * 40
        self.component["version"] = "0.1.0"

    def test_build_manifest_and_elf_binding(self):
        original = gate.load(self.manifest)
        for change in (
            {"schema_version": True},
            {"opensta_linked": False},
            {"opensta_linked": 1},
            {"timing_backend_capabilities": ["ista_inc"]},
            {"timing_backend_capabilities": "opensta"},
            {"profile": "cpu"},
            {"version": ""},
            {"placeopt_commit": "unknown"},
            {"placeopt_commit": "", "git_commit": "a" * 40},
            {"placeopt_commit": False, "git_commit": "a" * 40},
            {"ecc_tools_commit": ""},
            {"opensta_commit": None},
            {"opensta_commit": "not-a-commit"},
            {"elf_sha256": "0" * 64},
            {"elf_relpath": "../outside"},
            {"elf_relpath": "share/ecc-placeopt/licenses/NOTICE"},
            {"entrypoint_relpath": "../outside"},
            {"entrypoint_relpath": "share/ecc-placeopt/licenses/NOTICE"},
        ):
            gate.write(self.manifest, original | change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.audit()
        self.manifest.write_text('{"schema_version":1,"schema_version":1}')
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.audit()

    def test_secondary_elf_paths_and_dependencies(self):
        lib = self.tree / "lib/extra.so"
        for option in ("--disable-new-dtags", "--enable-new-dtags"):
            library(lib, f"-Wl,{option},-rpath,$ORIGIN:/nix/store/bad")
            with self.subTest(option=option), self.assertRaisesRegex(ValueError, "Nix store"):
                self.audit()
        for name in ("libpython3.11.so", "libTorch_Python.so", "PYBIND11.so"):
            dep = self.root / name
            library(dep, f"-Wl,-soname,{name}")
            library(lib, "-Wl,--no-as-needed", dep)
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "dependency"):
                self.audit()

    def test_license_and_notice_required(self):
        for name, invalid in (
            ("LICENSE.opensta", b"GNU GENERAL PUBLIC LICENSE Version 2"),
            ("NOTICE", b"OpenSTA"),
        ):
            path = self.share / "licenses" / name
            original = path.read_bytes()
            path.unlink()
            with self.subTest(missing=name), self.assertRaises(ValueError):
                self.audit()
            for data in (invalid, original + b"\xff", original + b"x" * (4 << 20)):
                path.write_bytes(data)
                with self.subTest(name=name, size=len(data)), self.assertRaises(ValueError):
                    self.audit()
            path.write_bytes(original)
        (self.share / "licenses/NOTICE").rename(self.share / "licenses/NOTICE.opensta")
        self.audit()

    def test_symlink_escapes(self):
        for path in (
            self.tree,
            self.manifest,
            self.tree / "bin",
            self.share / "licenses",
            self.share / "licenses/LICENSE.opensta",
            self.share / "licenses/NOTICE",
        ):
            outside = path.rename(self.root / "outside")
            path.symlink_to(outside)
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.audit()
            path.unlink()
            outside.rename(path)
        destination = self.report / "licenses/ecc-placeopt-opensta-LICENSE.txt"
        destination.parent.mkdir(parents=True)
        destination.symlink_to(self.root / "outside")
        with self.assertRaisesRegex(ValueError, "unsafe"):
            self.audit()
        self.assertFalse((self.root / "outside").exists())

    def fetch(self, data, **kwargs):
        response = io.BytesIO(data)
        response.status = 200
        response.headers = HTTPMessage()
        response.headers["Content-Length"] = str(len(data))

        def opener(request, timeout):
            self.assertEqual(request.full_url, self.url)
            self.assertEqual(request.addresses, ["127.0.0.1"])
            return response

        return self.audit(policy=self.policy, opener=opener, **kwargs)

    def test_source_override_and_snapshot(self):
        data = opensta_archive()
        digest = hashlib.sha256(data).hexdigest()
        override = {"source_url_override": self.url, "source_sha_override": digest}
        with self.assertRaisesRegex(ValueError, "allow-insecure"):
            self.audit(policy=gate.StaticRedirects(), **override)
        for binding in ("test_override", "snapshot"):
            if binding == "snapshot":
                self.component.update(
                    opensta_source_archive_url=self.url,
                    opensta_source_archive_sha256=digest,
                    opensta_source_archive_size=len(data),
                )
                override["source_sha_override"] = "0" * 64
            audit = self.fetch(data, **override)
            self.assertEqual(audit["source_binding"], binding)
            self.assertTrue(audit["source_verified"])
            self.assertEqual(audit["source_archive_size"], len(data))
            self.assertEqual((self.report / audit["retained_archive"]).read_bytes(), data)
            self.assertEqual(
                (self.report / "licenses/opensta-SOURCE-LICENSE.txt").read_bytes(), GPL3
            )
            notice = (
                self.report / "licenses/placeopt-opensta-GPL-3.0-or-later-notice.txt"
            ).read_text()
            self.assertIn(self.url, notice)
            self.assertIn(digest, notice)

    def test_opensta_override_arguments(self):
        url = ["--opensta-source-url", self.url]
        checksum = ["--opensta-source-sha256", HASH]
        insecure = ["--allow-insecure-upstream"]
        for args in (
            url + checksum,
            insecure + url,
            insecure + checksum,
            insecure + url + ["--opensta-source-sha256", "bad"],
        ):
            with (
                self.subTest(args=args),
                patch.object(sys, "argv", ["run-gate.py", *args]),
                patch.object(sys, "stderr", io.StringIO()) as stderr,
                self.assertRaises(SystemExit) as error,
            ):
                gate.main()
            self.assertEqual(error.exception.code, 2)
            self.assertIn("OpenSTA overrides require", stderr.getvalue())

    def test_invalid_source_identity(self):
        data = opensta_archive()
        digest = hashlib.sha256(data).hexdigest()
        for url, checksum, size in (
            (None, digest, len(data)),
            (self.url, None, len(data)),
            (self.url + "#fragment", digest, len(data)),
            (self.url, "invalid", len(data)),
            (self.url, "0" * 64, len(data)),
            (self.url, digest, len(data) + 1),
            (self.url, digest, True),
            (self.url, digest, 0),
        ):
            self.component.update(
                opensta_source_archive_url=url,
                opensta_source_archive_sha256=checksum,
                opensta_source_archive_size=size,
            )
            with self.subTest(url=url, checksum=checksum, size=size), self.assertRaises(ValueError):
                self.fetch(data)

    def test_invalid_opensta_source_archives(self):
        link = tarfile.TarInfo("link")
        link.type, link.linkname = tarfile.SYMTYPE, "../outside"
        fifo = tarfile.TarInfo("fifo")
        fifo.type = tarfile.FIFOTYPE
        for data in (
            opensta_archive(license_text=b"MIT"),
            opensta_archive(license_text=b"GNU GENERAL PUBLIC LICENSE\nVersion 3\n"),
            opensta_archive(license_text=b"\xff\xfe"),
            opensta_archive(license_text=b""),
            opensta_archive(source=b""),
            opensta_archive(cmake=b"project(Unrelated)\n", source_name="src/unrelated.c"),
            opensta_archive(cmake=None),
            opensta_archive(extra=link),
            opensta_archive(extra=fifo),
            *(
                opensta_archive(extra=tarfile.TarInfo(path))
                for path in ("../escape", "/root", "a\\b")
            ),
        ):
            digest = hashlib.sha256(data).hexdigest()
            with self.subTest(digest=digest), self.assertRaises(ValueError):
                self.fetch(data, source_url_override=self.url, source_sha_override=digest)
            self.assertFalse(list(self.report.glob("sources/opensta-*.tar.gz")))


class AuditTests(Fixture):
    def test_kepler_real_elf_and_disallowed_dependency(self):
        tree = self.root / "kepler"
        tree.mkdir()
        component = self.snap["components"]["kepler-formal"]

        def audit():
            return gate.kepler_dependencies_audit(tree, component, self.report)

        with self.assertRaisesRegex(ValueError, "no Kepler ELF"):
            audit()
        shutil.copyfile("/usr/bin/true", tree / "kepler-formal")
        put(tree / "LICENSE", b"Apache-2.0")
        (tree / "NOTICE").symlink_to("LICENSE")
        self.assertEqual(audit()["elf_count"], 1)
        graph = gate.load(
            self.report / "licenses/kepler-formal-dependencies-audit.json",
        )
        self.assertEqual(graph["unresolved"], [])
        dependencies = graph["transitive_dependencies"]
        external = [item for item in dependencies if not item["in_tree"]]
        self.assertTrue(any("libc.so.6" in item["SONAME"] for item in external))
        for item in external:
            self.assertEqual(item["sha256"], gate.sha256(Path(item["path"])))
            self.assertIn(item["path"], graph["dt_needed"])
        self.assertFalse((self.report / "licenses/kepler-formal/NOTICE").is_symlink())
        self.assertEqual(
            (self.report / "licenses/kepler-formal/LICENSE").read_bytes(), b"Apache-2.0"
        )
        library(self.root / "libreadline.so", "-Wl,-soname,libreadline.so")
        library(
            tree / "second.so",
            "-Wl,--no-as-needed",
            "-Wl,-rpath,$ORIGIN",
            f"-L{self.root}",
            "-lreadline",
        )
        with self.assertRaisesRegex(ValueError, "libreadline.so"):
            audit()
        graph = gate.load(
            self.report / "licenses/kepler-formal-dependencies-audit.json",
        )
        self.assertIn("libreadline.so", graph["dt_needed"]["second.so"])
        self.assertTrue(
            any("$ORIGIN" in item["RUNPATH"] + item["RPATH"] for item in graph["elf"]),
        )

    def test_packaged_kepler_wrapper(self):
        tree = self.root / "kepler"
        lib = tree / "lib"
        wrapper = tree / "kepler-formal"
        component = self.snap["components"]["kepler-formal"]

        def audit():
            return gate.kepler_dependencies_audit(tree, component, self.report)

        library(lib / "libnaja_runtime.so", "-Wl,--no-as-needed", "-lc")
        library(lib / "libtbb.so.12", "-Wl,-soname,libtbb.so.12")
        library(
            tree / "bin/kepler-formal",
            "-Wl,--enable-new-dtags,-rpath,$ORIGIN/../bazel-out/k8-opt/bin",
            "-Wl,--no-as-needed",
            f"-L{lib}",
            "-lnaja_runtime",
            "-l:libtbb.so.12",
        )
        for script in (
            'DIR=$(dirname "$0")\nexport LD_LIBRARY_PATH="$DIR/lib"\nexec "$DIR/bin/kepler-formal" "$@"',
            (
                'SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"\n'
                'export LD_LIBRARY_PATH="${SCRIPT_DIR}/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"\n'
                'exec "${SCRIPT_DIR}/bin/kepler-formal" "$@"'
            ),
        ):
            put(wrapper, f"#!/bin/sh\n{script}\n".encode())
            audit()
            graph = gate.load(
                self.report / "licenses/kepler-formal-dependencies-audit.json",
            )
            self.assertEqual(graph["wrapper_ld_library_path"], ["lib"])
            self.assertEqual(
                graph,
                gate.load(self.report / "sources/kepler-formal-source.json"),
            )
            self.assertIn("libc.so.6", graph["dt_needed"]["lib/libnaja_runtime.so"])
            self.assertFalse(graph["unresolved"])
        wrapper.unlink()
        with self.assertRaisesRegex(ValueError, "unresolved Kepler"):
            audit()
        put(wrapper, b'export LD_LIBRARY_PATH="$(dirname "$0")/lib"\n')
        library(self.root / "libreadline.so", "-Wl,-soname,libreadline.so")
        library(
            lib / "libtbb.so.12",
            "-Wl,--no-as-needed",
            f"-L{self.root}",
            "-lreadline",
        )
        with self.assertRaisesRegex(ValueError, "libreadline.so"):
            audit()
        graph = gate.load(self.report / "sources/kepler-formal-source.json")
        self.assertIn("libreadline.so", graph["dt_needed"]["lib/libtbb.so.12"])

    def test_wrapper_directories_and_search_order(self):
        tree = self.root / "kepler"
        (tree / "lib").mkdir(parents=True)
        (tree / "extra").mkdir()
        (tree / "escape").symlink_to(self.root)
        wrapper = tree / "kepler-formal"
        for name in ("extra", "escape", "missing", "..", "/usr/lib", "$UNKNOWN"):
            entry = name if name.startswith("/") else "$BASE/" + name
            put(
                wrapper,
                f'ROOT=$(dirname "$0")\nBASE="$ROOT"\nexport LD_LIBRARY_PATH="${{ROOT}}/lib:{entry}"\n'.encode(),
            )
            if name == "extra":
                self.assertEqual(
                    gate.wrapper_library_paths(tree),
                    [tree / "lib", tree / "extra"],
                )
            else:
                with self.subTest(name=name), self.assertRaises(ValueError):
                    gate.wrapper_library_paths(tree)
        item = {"RPATH": ["$ORIGIN/r"], "RUNPATH": ["$ORIGIN/run"]}
        args = (wrapper, item, (tree / "ancestor",), [tree / "lib"], [tree / "system"])
        self.assertEqual(
            gate.library_search(*args)[0],
            [tree / p for p in ("ancestor", "lib", "run", "system")],
        )
        item["RUNPATH"] = []
        self.assertEqual(
            gate.library_search(*args)[0],
            [tree / p for p in ("r", "ancestor", "lib", "system")],
        )

    def test_wrapper_symlink_or_unexported_path(self):
        tree = self.root / "kepler"
        (tree / "lib").mkdir(parents=True)
        wrapper = tree / "kepler-formal"
        put(wrapper, b'DIR=$(dirname "$0")\nLD_LIBRARY_PATH="$DIR/lib"\n')
        self.assertEqual(gate.wrapper_library_paths(tree), [])
        wrapper.write_bytes(wrapper.read_bytes() + b"export LD_LIBRARY_PATH\n")
        self.assertEqual(gate.wrapper_library_paths(tree), [tree / "lib"])
        wrapper.rename(tree / "script")
        wrapper.symlink_to("script")
        self.assertEqual(gate.wrapper_library_paths(tree), [])

    def test_kepler_external_transitive_dependency(self):
        tree, external = self.root / "kepler", self.root / "external"
        component = self.snap["components"]["kepler-formal"]
        library(external / "libreadline.so", "-Wl,-soname,libreadline.so")
        library(
            external / "libmid.so",
            "-Wl,--no-as-needed",
            f"-L{external}",
            "-lreadline",
        )
        library(
            tree / "app.so",
            "-Wl,--disable-new-dtags,-rpath,$ORIGIN/../external",
            "-Wl,--no-as-needed",
            f"-L{external}",
            "-lmid",
        )
        with self.assertRaisesRegex(ValueError, "disallowed Kepler"):
            gate.kepler_dependencies_audit(tree, component, self.report)
        graph = gate.load(
            self.report / "licenses/kepler-formal-dependencies-audit.json",
        )
        self.assertEqual(
            graph,
            gate.load(self.report / "sources/kepler-formal-source.json"),
        )
        self.assertEqual(graph["disallowed"], ["libreadline.so"])
        self.assertFalse(graph["unresolved"])
        self.assertEqual(
            graph["dt_needed"][str(external / "libmid.so")],
            ["libreadline.so"],
        )
        self.assertEqual(
            {item["path"] for item in graph["transitive_dependencies"]},
            {str(external / name) for name in ("libmid.so", "libreadline.so")},
        )

    def test_kepler_runpath_and_missing_dependency(self):
        tree = self.root / "kepler"
        component = self.snap["components"]["kepler-formal"]
        lib = tree / "lib/libmissing_dep_xyz.so"
        library(lib)
        library(
            tree / "app.so",
            "-Wl,--enable-new-dtags,-rpath,${ORIGIN}/lib",
            "-Wl,--no-as-needed",
            f"-L{lib.parent}",
            "-lmissing_dep_xyz",
        )
        gate.kepler_dependencies_audit(tree, component, self.report)
        audit = self.report / "licenses/kepler-formal-dependencies-audit.json"
        self.assertTrue(gate.load(audit)["transitive_dependencies"][0]["in_tree"])
        lib.unlink()
        with self.assertRaisesRegex(ValueError, "unresolved Kepler"):
            gate.kepler_dependencies_audit(tree, component, self.report)
        self.assertEqual(
            gate.load(audit)["unresolved"],
            [{"requester": "app.so", "needed": lib.name}],
        )

    def test_invalid_external_elf_recorded(self):
        tree = self.root / "kepler"
        lib = self.root / "libinvalid_fixture.so"
        library(lib)
        library(tree / "app.so", "-Wl,--no-as-needed", str(lib))
        put(lib, b"\x7fELFtruncated")
        with self.assertRaisesRegex(ValueError, "unresolved Kepler"):
            gate.kepler_dependencies_audit(
                tree, self.snap["components"]["kepler-formal"], self.report
            )
        audit = gate.load(self.report / "sources/kepler-formal-source.json")
        self.assertEqual(
            audit["unresolved"],
            [{"requester": "app.so", "needed": str(lib)}],
        )

    def test_kepler_disallowed_soname(self):
        tree = self.root / "kepler"
        library(tree / "innocent.so", "-Wl,-soname,libGMP.so.1")
        with self.assertRaisesRegex(ValueError, "libGMP"):
            gate.kepler_dependencies_audit(
                tree, self.snap["components"]["kepler-formal"], self.report
            )

    def test_kepler_without_system_license(self):
        tree = self.root / "kepler"
        tree.mkdir()
        shutil.copyfile("/usr/bin/true", tree / "kepler-formal")
        component = self.snap["components"]["kepler-formal"]
        license_file = self.report / "licenses/kepler-formal-LICENSE.txt"
        is_file = Path.is_file

        def without_apache(path):
            return path != Path("/usr/share/common-licenses/Apache-2.0") and is_file(
                path,
            )

        with patch.object(Path, "is_file", without_apache):
            gate.kepler_dependencies_audit(tree, component, self.report)
            notice = license_file.read_text()
            self.assertIn("https://www.apache.org/licenses/LICENSE-2.0", notice)
            self.assertIn("https://github.com/openecos-projects/kepler-formal", notice)
            put(tree / "NOTICE", b"notice")
            gate.kepler_dependencies_audit(tree, component, self.report)
            self.assertEqual(license_file.read_bytes(), b"notice")
            put(tree / "docs/LICENSE.txt", b"license")
            gate.kepler_dependencies_audit(tree, component, self.report)
            self.assertEqual(license_file.read_bytes(), b"license")

    def test_sbom_without_mirrors(self):
        del self.snap["components"]["ecc"]["mirrors"]
        gate.sbom(
            self.snap,
            HASH,
            {
                "version": "0.30.2",
                "source_archive_url": "https://github.com/source.tgz",
                "source_archive_sha256": ARCHIVE_HASH,
            },
            {
                "version": "0.1.0",
                "ecc_tools_commit": "b" * 40,
                "opensta_upstream": OPENSTA_UPSTREAM,
            },
            self.report,
        )
        packages = gate.load(self.report / "sbom.spdx.json")["packages"]
        locations = {p["name"]: p["downloadLocation"] for p in packages}
        for name in self.snap["components"]:
            self.assertEqual(locations[name], "NOASSERTION")
        opensta = next(p for p in packages if p["name"] == "opensta")
        self.assertEqual(opensta["versionInfo"], "ecc-tools@" + "b" * 12)
        self.assertNotIn("checksums", opensta)

    def klayout(self, tree, merged=True):
        policy = gate.StaticRedirects(True, {"127.0.0.1"})
        return gate.klayout_gpl_audit(
            tree,
            self.snap["components"]["ecc"],
            merged,
            self.report,
            policy,
            gate.static_opener(policy),
        )

    def test_klayout_missing_version_and_bad_archives(self):
        self.upstream()
        tree = self.root / "ecc"
        lib = tree / "klayout/dbcore.so"
        library(lib)
        with self.assertRaisesRegex(ValueError, "unable to identify"):
            self.klayout(tree)
        self.assertFalse(self.requests)
        library(lib, "-Wl,-soname,libklayout_db.so.0.30.2")
        ecc = self.snap["components"]["ecc"]
        ecc["klayout_source_archive_sha256"] = ARCHIVE_HASH
        for suffix, error in (
            ("/broken", gate.HTTPError),
            ("/invalid.tgz", ValueError),
            ("/encoded", ValueError),
            ("/html", ValueError),
        ):
            ecc["klayout_source_archive_url"] = self.base + suffix
            with self.subTest(suffix=suffix), self.assertRaises(error):
                self.klayout(tree)
        ecc["klayout_source_archive_url"] = self.base + "/source.tar.gz"
        for bad in ("a" * 64, ARCHIVE_HASH.upper(), None):
            ecc["klayout_source_archive_sha256"] = bad
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                self.klayout(tree)
        ecc["klayout_source_archive_sha256"] = ARCHIVE_HASH
        self.assertEqual(self.klayout(tree)["version"], "0.30.2")

    def test_klayout_source_identity(self):
        self.upstream()
        tree = self.root / "ecc"
        lib = tree / "klayout/dbcore.so"
        library(lib, "-Wl,-soname,libklayout_db.so.0.31.0")
        with self.assertRaisesRegex(ValueError, "no authenticated"):
            self.klayout(tree)
        ecc = self.snap["components"]["ecc"]
        url = self.base + "/source.tar.gz"
        for field, value in (
            ("source_archive_sha256", ARCHIVE_HASH),
            ("klayout_source_archive_url", url),
        ):
            ecc[field] = value
            with self.assertRaisesRegex(ValueError, "source archive"):
                self.klayout(tree)
            del ecc[field]
        policy = gate.StaticRedirects()
        with self.assertRaisesRegex(ValueError, "allow-insecure"):
            gate.klayout_identity(tree, ecc, "0.30.2", policy, url, ARCHIVE_HASH)
        pin = gate.klayout_identity(tree, ecc, "0.30.2", policy)
        self.assertEqual(pin[0], "gate_lock")
        self.assertEqual(
            pin[2:],
            (
                "1d1b919f02b24d579c8c063407352e39a86b74c3149572d4880a0fae83634ba5",
                3846876,
            ),
        )
        self.assertFalse(self.requests)
        library(lib, "-Wl,-soname,libklayout_db.so.0.30.2")
        lock = tree / "uv.lock"
        for size in (len(ARCHIVE) + 1, len(ARCHIVE)):
            lock.write_text(f"""[[package]]
name = "klayout"
version = "0.30.2"
sdist = {{ url = "{url}", hash = "sha256:{ARCHIVE_HASH}", size = {size} }}
""")
            if size != len(ARCHIVE):
                with self.assertRaisesRegex(ValueError, "size mismatch"):
                    self.klayout(tree)
            else:
                self.assertEqual(self.klayout(tree)["source_binding"], "ecc_tree_lock")
        ecc.update(source_archive_url=url, source_archive_sha256=ARCHIVE_HASH)
        self.assertEqual(self.klayout(tree)["source_binding"], "snapshot")

    def test_klayout_rejects_authenticated_bad_archives(self):
        self.upstream()
        tree = self.root / "ecc"
        library(tree / "klayout/dbcore.so", "-Wl,-soname,libklayout_db.so.0.30.2")
        ecc = self.snap["components"]["ecc"]
        ecc["klayout_source_archive_url"] = self.base + "/source.tar.gz"
        link = tarfile.TarInfo("klayout-0.30.2/link")
        link.type, link.linkname = tarfile.SYMTYPE, "../../outside"
        fifo = tarfile.TarInfo("fifo")
        fifo.type = tarfile.FIFOTYPE
        for data in (
            gzip.compress(b"plain text"),
            sdist(tarfile.TarInfo("../escape")),
            sdist(tarfile.TarInfo("/absolute")),
            sdist(link),
            sdist(fifo),
            sdist(omit="src/db.cc"),
            sdist(omit="LICENSE"),
            sdist(omit="PKG-INFO"),
            sdist(version="0.29.0"),
        ):
            self.server.archive = data
            ecc["klayout_source_archive_sha256"] = hashlib.sha256(data).hexdigest()
            with (
                self.subTest(checksum=ecc["klayout_source_archive_sha256"]),
                self.assertRaises(ValueError),
            ):
                self.klayout(tree)
            self.assertFalse((self.report / "sources/klayout-0.30.2.tar.gz").exists())

    def test_klayout_source_retention_limit(self):
        self.upstream()
        tree = self.root / "ecc"
        library(tree / "klayout/dbcore.so", "-Wl,-soname,libklayout_db.so.0.30.2")
        self.snap["components"]["ecc"].update(
            klayout_source_archive_url=self.base + "/source.tar.gz",
            klayout_source_archive_sha256=ARCHIVE_HASH,
        )
        retained = self.report / "sources/klayout-0.30.2.tar.gz"
        with (
            patch.object(gate, "MAX_RETAINED_SOURCE_BYTES", len(ARCHIVE) - 1),
            self.assertRaisesRegex(ValueError, "retention limit"),
        ):
            self.klayout(tree)
        self.assertFalse(retained.exists())
        self.assertFalse((self.report / "sources/klayout-source.json").exists())
        with patch.object(gate, "MAX_RETAINED_SOURCE_BYTES", len(ARCHIVE)):
            result = self.klayout(tree)
        self.assertTrue(result["source_verified"])
        self.assertEqual(self.report / result["retained_archive"], retained)
        self.assertEqual(retained.read_bytes(), ARCHIVE)

    def test_klayout_version_evidence(self):
        metadata = self.root / "METADATA"
        put(metadata, b"Version: 0.30.2\n")
        abi = {"path": "python3.13/klayout/libklayout_db.so.0", "SONAME": []}
        minor = {"path": "libklayout_db.so.0.30", "SONAME": []}
        self.assertIsNone(gate.klayout_version([], [abi]))
        self.assertEqual(gate.klayout_version([metadata], [abi, minor]), "0.30.2")
        exact = abi | {"SONAME": ["libklayout_db.so.0.30.2"]}
        self.assertEqual(gate.klayout_version([], [minor, exact]), "0.30.2")
        for other in (
            abi | {"path": "libklayout_db.so.1"},
            abi | {"SONAME": ["libklayout_db.so.1"]},
            abi | {"path": "libklayout_db.so.0.31.0"},
            abi | {"SONAME": ["libklayout_db.so.0.31"]},
            minor | {"SONAME": ["libklayout_db.so.0.30.1"]},
            exact | {"path": "libklayout_db.so.0.30.3"},
        ):
            with self.subTest(other=other):
                with self.assertRaisesRegex(ValueError, "conflicting bundled KLayout versions"):
                    gate.klayout_version([metadata], [other])
                with self.assertRaisesRegex(ValueError, "conflicting bundled KLayout versions"):
                    gate.klayout_version([], [exact, other])
        for name in ("_version.py", "__init__.py"):
            module = self.root / name
            put(module, b'__version__ = "0.30.3"\n')
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(ValueError, "conflicting KLayout metadata versions"),
            ):
                gate.klayout_version([metadata, module], [abi])

    def test_klayout_version_headers(self):
        metadata = self.root / "METADATA"
        metadata.write_bytes(b"Name: klayout\r\nVERSION: 0.30.2\r\n\r\nVersion: example\r\n")
        self.assertEqual(gate.klayout_version([metadata], []), "0.30.2")
        metadata.write_text("version: 0.31.0rc1\n")
        with self.assertRaisesRegex(ValueError, "unsupported KLayout metadata version"):
            gate.klayout_version([metadata], [])

    def test_klayout_folded_version_headers(self):
        metadata = self.root / "METADATA"
        metadata.write_text("Name: klayout\nVersion:\n 0.30.2\n\nBody\n")
        self.assertEqual(gate.klayout_version([metadata], []), "0.30.2")
        for header in ("0.30.2\n .post1", "=?utf-8?q?0.30.2=0D?=", "=?utf-8?q?=0A0.30.2?="):
            metadata.write_text(f"Name: klayout\nversion: {header}\n\nBody\n")
            with (
                self.subTest(header=header),
                self.assertRaisesRegex(ValueError, "unsupported KLayout metadata version"),
            ):
                gate.klayout_version([metadata], [])
        metadata.write_text("Version: 0.30.2\nversion: 0.31.0\n")
        with self.assertRaisesRegex(ValueError, "conflicting KLayout metadata versions"):
            gate.klayout_version([metadata], [])

    def test_klayout_version_import(self):
        metadata = self.root / "METADATA"
        metadata.write_text("Name: klayout\nVersion: 0.30.2\n")
        module = self.root / "__init__.py"
        for source in (".tl", "klayout.tl", "._version", "klayout._version"):
            with self.subTest(source=source):
                module.write_text(f"from {source} import __version__\n")
                self.assertIsNone(gate.klayout_version([module], []))
                self.assertEqual(gate.klayout_version([metadata, module], []), "0.30.2")

    def test_klayout_declarative_metadata(self):
        module = self.root / "__init__.py"
        module.write_text(
            '"""KLayout package."""\n'
            "from __future__ import annotations\n"
            "from . import db\n"
            "from .tl.core import helper\n"
            "from klayout import lay\n"
            "from klayout.rdb import ReportDatabase\n"
            "from ._version import version as __version__\n"
            '__all__ = ["__version__"]\n'
            "version_info = (0, 30, 2)\n"
            "releases: list = [(0, 30, 2)]\n"
            "description: str\n"
            'version: "str" = "0.30.2"\n'
            "pass\n"
        )
        self.assertEqual(gate.klayout_version([module], []), "0.30.2")

    def test_klayout_python_metadata_encodings(self):
        module = self.root / "__init__.py"
        version = b'__version__ = "0.30.2"\n'
        for prefix in (b"\xef\xbb\xbf", b"# coding: utf-8\n", b"# coding: ascii\n"):
            with self.subTest(prefix=prefix):
                module.write_bytes(prefix + version)
                self.assertEqual(gate.klayout_version([module], []), "0.30.2")

        for source in (
            b"# coding: unicode_escape\n"
            + version
            + b"# note\\nfrom sys import version as __version__\n",
            b"# coding: unicode_escape\n" + version + b'# note\\n__version__ = "0.31.0"\n',
            b"# coding: raw_unicode_escape\n" + version,
            b"# coding: latin-1\n" + version,
            b"# coding: utf-16\n" + version,
            b"# coding: nonexistent-codec\n" + version,
        ):
            with (
                self.subTest(source=source),
                self.assertRaisesRegex(ValueError, "unsupported KLayout metadata encoding"),
            ):
                module.write_bytes(source)
                gate.klayout_version([module], [])

    def test_klayout_invalid_metadata_bytes(self):
        for name, data in (
            ("_version.py", b'__version__ = "0.30.2"\n# \xff\n'),
            ("__init__.py", b'__version__ = "0.30.2"\n# \x00\n'),
            ("METADATA", b"Version: 0.30.2\n\n\xff"),
            ("METADATA", b"Version: 0.30.2\n\n\x00"),
        ):
            path = self.root / name
            path.write_bytes(data)
            with (
                self.subTest(name=name, data=data),
                self.assertRaisesRegex(ValueError, "invalid KLayout metadata encoding"),
            ):
                gate.klayout_version([path], [])

    def test_klayout_python_version_assignments(self):
        module = self.root / "_version.py"
        for assignment in (
            '__version__ = "0.30.2"',
            '__version__: str = "0.30.2"',
            '__version__ = version = "0.30.2"',
        ):
            with self.subTest(assignment=assignment):
                module.write_text(f"{assignment}\n")
                self.assertEqual(gate.klayout_version([module], []), "0.30.2")
        for assignment in (
            '__version__: str = "0.31.0rc1"',
            '__version__ = version = "0.31.0.post1"',
            'other = version = "0.31.0rc1"',
        ):
            module.write_text(f'__version__ = "0.30.2"\n{assignment}\n')
            with (
                self.subTest(assignment=assignment),
                self.assertRaisesRegex(ValueError, "unsupported KLayout metadata version"),
            ):
                gate.klayout_version([module], [])
        module.write_text("__version__ =")
        with self.assertRaisesRegex(ValueError, "invalid KLayout metadata syntax in _version.py"):
            gate.klayout_version([module], [])

    def test_klayout_metadata_dunder_bindings(self):
        module = self.root / "__init__.py"
        for statement in (
            '__package__ = "other"\nfrom .tl import __version__',
            "__spec__ = None\nfrom .tl import __version__",
            '__path__ = ["other"]\nfrom .tl import __version__',
            '__name__ = "other"\nfrom .tl import __version__',
            "__builtins__ = ()",
            '__package__: str = "other"',
            "__package__: str",
            '__version__ = __package__ = "0.30.2"',
            "from .tl import helper as __package__\nfrom .tl import __version__",
            "from .tl import __spec__",
            "from . import db as __name__",
            "from klayout.tl import version as __all__",
        ):
            module.write_text(f"{statement}\n")
            with (
                self.subTest(statement=statement),
                self.assertRaisesRegex(ValueError, "unsupported KLayout metadata statement"),
            ):
                gate.klayout_version([module], [])

    def test_klayout_unsupported_metadata_imports(self):
        module = self.root / "__init__.py"
        for statement in (
            "from sys import version as __version__",
            "from sys import *",
            "from .tl import *",
            "from .tl import other as __version__",
            "from .db import __version__",
            "from klayout.tl import __version__, other as version",
            "from klayout import version",
            "from .tl.core import __version__",
            "from ..tl import __version__",
            "from . import unknown",
            "from . import db, unknown as lay",
            "from .unknown import helper",
            "from klayout import unknown",
            "from klayout.unknown import helper",
            "from klayout_extra import helper",
            "from sys import path",
            "from __future__ import annotations as future",
            "from __future__ import annotations, division",
            "import sys",
        ):
            module.write_text(f'__version__ = "0.30.2"\n{statement}\n')
            with (
                self.subTest(statement=statement),
                self.assertRaisesRegex(ValueError, "unsupported KLayout metadata statement"),
            ):
                gate.klayout_version([module], [])

    def test_klayout_unsupported_metadata_expressions(self):
        module = self.root / "_version.py"
        for statement in (
            'version = "0.30." + "2"',
            "__version__ = 302",
            "__version__: str",
            'x: globals().__setitem__("__version__", "0.31.0")',
            '__version__: globals().__setitem__("__version__", "0.31.0") = "0.30.2"',
            "x: 42 = 1",
            "x: str = get_value()",
            "x = [(get_value(),)]",
            "x = other",
            "x = other[0]",
            "x = other.value",
            "x = [item for item in values]",
            "x = 1 + 2",
            "x = {}",
            "(other := 1)",
            "42",
        ):
            module.write_text(f'__version__ = "0.30.2"\n{statement}\n')
            with (
                self.subTest(statement=statement),
                self.assertRaisesRegex(ValueError, "unsupported KLayout metadata statement"),
            ):
                gate.klayout_version([module], [])

    def test_klayout_complex_version_targets(self):
        module = self.root / "_version.py"
        for assignment in (
            '__version__, version = "0.31.0", "0.31.0"',
            '[other, *version] = ["0.31.0", "0.31.0"]',
            '__version__ = other[0] = "0.30.2"',
            'version.value: str = "0.30.2"',
            '(__version__): str = "0.30.2"',
            'other[0]: str = "0.30.2"',
        ):
            module.write_text(f"{assignment}\n")
            with (
                self.subTest(assignment=assignment),
                self.assertRaisesRegex(ValueError, "unsupported KLayout metadata statement"),
            ):
                gate.klayout_version([module], [])

    def test_klayout_version_mutations(self):
        module = self.root / "_version.py"
        for mutation in (
            '__version__ += ".post1"',
            'if (version := "0.31.0"): pass',
            "del other, __version__",
            'globals()["__version__"] = "0.31.0"',
            'import sys\nsys.modules[__name__].__version__ = "0.31.0"',
            'sys.modules[__name__].__version__ = "0.31.0"',
            'globals().update({"__version__": "0.31.0"})',
            'setattr(__import__("sys").modules[__name__], "__version__", "0.31.0")',
            """exec('__version__ = "0.31.0"')""",
        ):
            module.write_text(f'__version__ = "0.30.2"\n{mutation}\n')
            with (
                self.subTest(mutation=mutation),
                self.assertRaisesRegex(ValueError, "unsupported KLayout metadata statement"),
            ):
                gate.klayout_version([module], [])

    def test_klayout_unsupported_version_bindings(self):
        module = self.root / "__init__.py"
        bindings = [
            'for __version__, version in [("0.31.0", "0.31.0")]: pass',
            'for __version__ in ("0.30.2.post1",): pass',
            'match ("0.31.0", "0.31.0"):\n    case (__version__, version): pass',
            "match values:\n    case [*version]: pass",
            "match values:\n    case {**version}: pass",
            "with ctx as __version__: pass",
            "try:\n    pass\nexcept Exception as __version__:\n    pass",
            "async def f():\n    async for version in values: pass",
            "async def f():\n    async with ctx as version: pass",
            "[version for version in values]",
            'if enabled:\n    __version__ = "0.30.2"',
            'def f():\n    version: str = "0.30.2"',
            "def version(): pass",
            "async def __version__(): pass",
            "class version: pass",
            "def f(__version__): pass",
            "import version.info",
            "import pkg as __version__",
        ]
        if sys.version_info >= (3, 12):
            bindings.extend(("class C[version]: pass", "type __version__ = str"))
        for binding in bindings:
            module.write_text(f'__version__ = "0.30.2"\n{binding}\n')
            with (
                self.subTest(binding=binding),
                self.assertRaisesRegex(ValueError, "unsupported KLayout metadata statement"),
            ):
                gate.klayout_version([module], [])

    def test_klayout_unsupported_version_evidence(self):
        metadata = self.root / "METADATA"
        metadata.write_text("Version: 0.30.2\n")
        module = self.root / "__init__.py"
        for version in ("0.31.0rc1", "0.31.0.post1"):
            module.write_text(f'__version__ = "{version}"\n')
            with (
                self.subTest(version=version),
                self.assertRaisesRegex(ValueError, "unsupported KLayout metadata version"),
            ):
                gate.klayout_version([metadata, module], [])
        for item in (
            {"path": "libklayout_db.so.0.30.2rc1", "SONAME": []},
            {"path": "dbcore.so", "SONAME": ["libklayout_db.so.0.30.2.post1"]},
        ):
            with (
                self.subTest(item=item),
                self.assertRaisesRegex(ValueError, "unsupported KLayout library version"),
            ):
                gate.klayout_version([metadata], [item])

    def test_klayout_onedir_and_metadata(self):
        self.upstream()
        tree = self.root / "ecc"
        self.snap["components"]["ecc"].update(
            klayout_source_archive_url=self.base + "/source.tar.gz",
            klayout_source_archive_sha256=ARCHIVE_HASH,
        )
        internal = tree / "_internal"
        lib = internal / "klayout/dbcore.so"
        put(
            internal / "klayout-0.30.2.dist-info/METADATA",
            b"Name: klayout\nVersion: 0.30.2\n",
        )
        put(internal / "klayout/linker.so", b"GROUP ( libklayout_db.so )\n")
        with self.assertRaisesRegex(ValueError, "shared libraries"):
            self.klayout(tree)
        library(lib)
        shutil.copyfile(lib, internal / "libklayout_db.so.0")
        with self.assertRaises(ValueError):
            self.klayout(tree, False)
        result = self.klayout(tree)
        self.assertEqual(result["version"], "0.30.2")
        self.assertEqual(result["shared_libraries"], 2)
        gate.sbom(
            self.snap,
            HASH,
            result,
            {"version": "0.1.0", "opensta_upstream": OPENSTA_UPSTREAM},
            self.report,
        )
        packages = gate.load(self.report / "sbom.spdx.json")["packages"]
        package = next(p for p in packages if p["SPDXID"] == "SPDXRef-KLayout")
        url = self.base + "/source.tar.gz"
        self.assertEqual(package["downloadLocation"], url)
        self.assertEqual(
            package["checksums"],
            [{"algorithm": "SHA256", "checksumValue": ARCHIVE_HASH}],
        )
        licenses = self.report / "licenses"
        notice = (licenses / "klayout-GPL-3.0-or-later-notice.txt").read_text()
        self.assertIn(url, notice)
        self.assertIn(ARCHIVE_HASH, notice)
        audit = gate.load(self.report / "sources/klayout-source.json")
        self.assertEqual(audit["shared_libraries"][0]["sha256"], gate.sha256(lib))
        self.assertEqual(
            audit,
            gate.load(self.report / "licenses/klayout-gpl-audit.json"),
        )
        self.assertTrue(audit["source_verified"])
        self.assertEqual(audit["source_binding"], "snapshot")
        retained = "sources/klayout-0.30.2.tar.gz"
        self.assertEqual(audit["retained_archive"], retained)
        self.assertFalse((self.report / retained).is_symlink())
        self.assertEqual(gate.sha256(self.report / retained), ARCHIVE_HASH)
        self.assertIn(retained, package["sourceInfo"])
        self.assertEqual(
            (self.report / "licenses/klayout-SOURCE-LICENSE.txt").read_bytes(),
            b"GNU General Public License\n",
        )
        self.assertEqual(audit["source_archive_url"], url)
        self.assertEqual(audit["source_archive_sha256"], ARCHIVE_HASH)
        self.assertEqual(audit["source_archive_size"], len(ARCHIVE))
        self.assertEqual(
            audit["ecc_source"],
            gate.source(self.snap["components"]["ecc"]),
        )


MOCK_ECOSUP = r"""
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path
from urllib.request import urlopen

root = Path(__file__).parent
args = sys.argv[1:]
with (root / "calls").open("a") as log:
    print(json.dumps(args), file=log)
for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
    assert key not in os.environ and key.lower() not in os.environ
assert os.environ["no_proxy"] == os.environ["NO_PROXY"] == "127.0.0.1,localhost"
if "--trust-root" in args:
    i = args.index("--trust-root")
    assert Path(args[i+1]) == root / "root.json"
    del args[i:i+2]

if args[0] == "--mirror":
    base = args[1]
    assert base.startswith("http://127.0.0.1:")
    profile = args[args.index("--profile")+1]
    option = {"cli": "--with-toolchain", "studio": "--with-agent"}[profile]
    assert args[2:-1] == ["install", "--channel", "nightly", "--version", "v0.8.0-nightly.20261225",
                           "--profile", profile, option, "--pdk-profile", "standard",
                           "--expected-snapshot"]
    for path in ("mirrors", "channels/nightly", "snapshots/" + args[-1]):
        with urlopen(base + "/v1/" + path + ".json") as response:
            doc = json.load(response)
            assert doc["signatures"]
    trees = Path(os.environ["XDG_DATA_HOME"]) / "ecos/trees"
    components = doc["payload"]["components"]
    if profile == "cli":
        ids = ["ecc", "kepler-formal", "ecc-placeopt"]
        assert ids == doc["payload"]["suites"]["backend_default"]
    else:
        assert (trees / components["ecc"]["tree_sha256"]).is_dir()
        ids = ["ecos-agent", "ecc-fe", "slang", "verilator"]
        assert set(ids) <= set(doc["payload"]["suites"]["studio_agent"])
    for cid in ids:
        component = components[cid]
        digest = component["archive_sha256"]
        with urlopen(base + "/v1/objects/sha256/" + digest + "/" + component["archive_name"]) as response:
            assert hashlib.sha256(response.read()).hexdigest() == digest
        tree = component["tree_sha256"]
        shutil.copytree(root / "trees" / tree, trees / tree, symlinks=True)
elif args == ["--offline", "doctor", "--verify-integrity"]:
    (root / "doctor").touch()
elif args[:6] == ["--offline", "exec", "--profile", "studio", "--", "ecos-agent"]:
    assert (root / "doctor").exists()
    tree = Path(os.environ["XDG_DATA_HOME"]) / "ecos/trees" / ("c"*64)
    assert (tree / "ecos-agent").is_file()
    assert args[6:] == ["probe", "--json"]
    print((root / "probe.json").read_text())
else:
    assert (root / "doctor").exists()
    assert args[:5] == ["--offline", "exec", "--profile", "cli", "--"]
    cmd = args[5:]
    project = str(root / "work/gcd-project")
    if cmd == ["ecc", "version", "--json"]:
        print((root / "version.json").read_text())
    elif cmd == ["ecc-placeopt", "--version"]:
        print("ecc-placeopt 0.1.0 (cpu-opensta)")
    elif cmd == ["ecc", "pdk", "verify", "--profile", "standard", "--json"]:
        print((root / "verify.json").read_text())
    elif cmd == ["ecc", "init", project, "--example", "gcd"]:
        shutil.copytree(root / "gcd-project/rtl", Path(project) / "rtl")
    elif cmd == ["ecc", "flow", "edit", "--disable", "emir", "--yes", "--project", project]:
        (root / "disabled").touch()
    elif cmd == ["ecc", "run", "--project", project, "--workspace", "gcd-gate", "--json"]:
        assert (root / "disabled").exists()
        shutil.copytree(root / "gcd-project/gcd-gate", Path(project) / "gcd-gate")
    elif cmd[:2] == ["yosys", "-c"]:
        assert "yosys read_slang" in Path(cmd[-1]).read_text()
        Path("gcd_slang.v").write_text("module gcd(); endmodule")
    else:
        assert cmd == ["yosys-abc", "-c", "version"], cmd
"""


class IntegrationTests(Fixture):
    def setUp(self):
        super().setUp()
        self.upstream()
        trust = {"keys": {}}
        keys = {}
        for role in ("mirrors", "nightly"):
            private = self.root / role
            subprocess.run(
                ["openssl", "genpkey", "-algorithm", "ED25519", "-out", private],
                check=True,
            )
            public = subprocess.check_output(
                ["openssl", "pkey", "-in", private, "-pubout", "-outform", "DER"]
            )
            trust["keys"][role] = {
                "role": role,
                "public_key": base64.b64encode(public[-32:]).decode(),
            }
            keys[role] = (role, private)
        gate.write(self.root / "root.json", trust)
        routes = self.config | envelope.revision(0, envelope.now())
        gate.write(
            self.site / "v1/mirrors.json",
            envelope.sign("mirrors", routes, trust, *keys["mirrors"]),
        )
        self.sign_candidate()
        gate.write(self.root / "version.json", VERSION)
        gate.write(self.root / "verify.json", [VERIFY])
        gate.write(self.root / "probe.json", PROBE)
        for cid in ("ecos-agent", "ecc-fe", "slang", "verilator"):
            put(
                self.root / "trees" / self.snap["components"][cid]["tree_sha256"] / cid,
                b"fixture",
            )
        flow(self.project)
        kepler = self.root / "trees" / ("b" * 64)
        put(kepler / "NOTICE", b"Kepler")
        (kepler / "LICENSE").symlink_to("NOTICE")
        shutil.copyfile("/usr/bin/true", kepler / "kepler-formal")
        klayout = self.root / "trees" / ("a" * 64) / "ecc/_internal/klayout"
        library(klayout / "dbcore.so")
        put(klayout / "_version.py", b"__version__ = '0.30.2'")
        placeopt_tree(self.root / "trees" / self.snap["components"]["ecc-placeopt"]["tree_sha256"])
        self.binary = self.root / "ecosup"
        self.binary.write_text(f"#!{sys.executable}\n" + MOCK_ECOSUP)
        self.binary.chmod(0o755)

    def sign_candidate(self):
        trust = gate.load(self.root / "root.json")
        publish.point(
            self.site,
            self.snap,
            {},
            trust,
            ("nightly", self.root / "nightly"),
            candidate=True,
        )
        self.digest = envelope.digest(self.snap)

    def launch(self, *extra):
        env = os.environ.copy()
        for name in (
            "HOME",
            "XDG_DATA_HOME",
            "XDG_CACHE_HOME",
            "XDG_STATE_HOME",
            "XDG_CONFIG_HOME",
        ):
            env[name] = str(self.root / name)
        env.update(
            HTTP_PROXY="http://127.0.0.1:1",
            NO_PROXY="127.0.0.1",
            no_proxy="127.0.0.1",
            ECOS_GATE_MIRROR_ORDER="",
        )
        return subprocess.run(
            [
                sys.executable,
                SCRIPT,
                self.snap["channel"],
                self.snap["release_tag"],
                self.digest,
                "--report-dir",
                self.report,
                "--work-dir",
                self.root / "work",
                "--candidate-dir",
                self.site,
                "--allow-insecure-upstream",
                "--klayout-source-url",
                self.base + "/source.tar.gz",
                "--klayout-source-sha256",
                ARCHIVE_HASH,
                "--ecosup-bin",
                self.binary,
                *extra,
            ],
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )

    def test_signed_candidate_to_publication_report(self):
        run = self.launch()
        self.assertEqual(run.returncode, 0, run.stderr)
        calls = [
            json.loads(
                line,
            )
            for line in (self.root / "calls").read_text().splitlines()
        ]
        self.assertTrue(all("--trust-root" not in call for call in calls))
        self.assertEqual(calls[0][:2], calls[1][:2])
        self.assertIn("--with-toolchain", calls[0])
        self.assertIn("--with-agent", calls[1])
        self.assertIn(
            ["--offline", "exec", "--profile", "cli", "--", "ecc-placeopt", "--version"], calls
        )
        self.assertEqual(calls[2], ["--offline", "doctor", "--verify-integrity"])
        self.assertEqual(
            calls[5],
            [
                "--offline",
                "exec",
                "--profile",
                "studio",
                "--",
                "ecos-agent",
                "probe",
                "--json",
            ],
        )
        expected = [
            prefix + OBJECT.replace("ecc.tar.gz", cid + ".tar.gz")
            for cid in self.snap["components"]
            for prefix in ("/broken", "/ok")
        ]
        self.assertEqual([p for p, _ in self.requests], [*expected, "/source.tar.gz"])
        with (
            patch.dict(os.environ, GCD_GATE_IMAGE="test@sha256:" + HASH),
            patch.object(publish.subprocess, "run"),
        ):
            publish.combination(self.site, self.snap, self.report)
        result_file = self.report / "result.json"
        self.assertEqual(result_file.stat().st_mode & 0o777, 0o644)
        self.assertTrue(result_file.read_bytes().endswith(b"\n"))
        result = json.loads(result_file.read_bytes(), parse_float=self.fail)
        self.assertEqual(result["details"].keys(), set(publish.GATES))
        self.assertEqual(result["compatibility"], COMPAT)
        self.assertEqual(result["channel"], self.snap["channel"])
        self.assertEqual(result["release_tag"], self.snap["release_tag"])
        self.assertEqual(gate.GATES, publish.GATES)
        self.assertEqual(
            result["details"]["klayout_gpl_audit"]["source_binding"],
            "test_override",
        )
        sbom = gate.load(self.report / "sbom.spdx.json")
        self.assertEqual(sbom["spdxVersion"], "SPDX-2.3")
        self.assertEqual(sbom["dataLicense"], "CC0-1.0")
        self.assertEqual(
            {p["name"] for p in sbom["packages"]},
            {"ecos-snapshot", "klayout", "opensta", *self.snap["components"]},
        )
        self.assertEqual(len(sbom["relationships"]), len(sbom["packages"]))
        packages = {p["name"]: p for p in sbom["packages"]}
        self.assertEqual(packages["opensta"]["SPDXID"], "SPDXRef-OpenSTA")
        self.assertEqual(packages["opensta"]["licenseDeclared"], "GPL-3.0-or-later")
        self.assertEqual(packages["opensta"]["versionInfo"], "c" * 40)
        self.assertEqual(packages["opensta"]["downloadLocation"], OPENSTA_UPSTREAM)
        self.assertNotIn("sourceInfo", packages["opensta"])
        self.assertIn(
            {
                "spdxElementId": packages["ecc-placeopt"]["SPDXID"],
                "relationshipType": "CONTAINS",
                "relatedSpdxElement": "SPDXRef-OpenSTA",
            },
            sbom["relationships"],
        )
        self.assertEqual(
            gate.load(self.report / "sources/placeopt-opensta-source.json"),
            result["details"]["placeopt_opensta_gpl_audit"],
        )
        sources = gate.load(self.report / "sources/snapshot-sources.json")
        self.assertEqual(sources["components"].keys(), self.snap["components"].keys())
        self.assertEqual(sources["components"]["ecc"]["archive_sha256"], HASH)
        self.assertEqual(
            gate.load(self.report / "sources/klayout-source.json")["version"], "0.30.2"
        )
        for path in (
            "components/ecc-placeopt/share/ecc-placeopt/licenses/NOTICE",
            "ecc-placeopt/share/ecc-placeopt/licenses/LICENSE.opensta",
            "ecc-placeopt/share/ecc-placeopt/licenses/NOTICE",
            "ecc-placeopt-opensta-LICENSE.txt",
            "placeopt-opensta-GPL-3.0-or-later-notice.txt",
            "placeopt-opensta-gpl-audit.json",
            "components/kepler-formal/NOTICE",
            "kepler-formal/NOTICE",
            "kepler-formal-LICENSE.txt",
            "klayout-GPL-3.0-or-later-notice.txt",
        ):
            self.assertTrue((self.report / "licenses" / path).stat().st_size)
        self.assertFalse(any(file.is_symlink() for file in self.report.rglob("*")))

    def test_cli_only_without_agent(self):
        del self.snap["suites"]["studio_agent"]
        for cid in ("ecos-agent", "ecc-fe", "slang", "verilator"):
            del self.snap["components"][cid]
        for key in ("ecos_agent_version", "ecos_agent_contract_major"):
            del self.snap["compatibility"][key]
        self.sign_candidate()
        run = self.launch()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn("studio", (self.root / "calls").read_text())
        self.assertEqual(
            gate.load(self.report / "result.json")["compatibility"],
            self.snap["compatibility"],
        )

    def test_opensta_cli_override(self):
        data = self.server.opensta = opensta_archive()
        run = self.launch(
            "--opensta-source-url",
            self.base + "/opensta.tar.gz",
            "--opensta-source-sha256",
            hashlib.sha256(data).hexdigest(),
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        audit = gate.load(self.report / "sources/placeopt-opensta-source.json")
        self.assertEqual(audit["source_binding"], "test_override")
        self.assertEqual((self.report / audit["retained_archive"]).read_bytes(), data)

    def test_placeopt_runtime_version_must_match_manifest(self):
        tree = self.root / "trees" / self.snap["components"]["ecc-placeopt"]["tree_sha256"]
        path = tree / "share/ecc-placeopt/build-manifest.json"
        gate.write(path, gate.load(path) | {"version": "0.2.0"})
        run = self.launch()
        self.assertEqual(run.returncode, 1)
        self.assertIn("ecc-placeopt version mismatch", run.stderr)
        self.assertFalse(gate.load(self.report / "result.json")["placeopt_opensta_gpl_audit"])

    def test_signed_opensta_source(self):
        data = self.server.opensta = opensta_archive()
        digest = hashlib.sha256(data).hexdigest()
        url = self.base + "/opensta.tar.gz"
        self.snap["components"]["ecc-placeopt"].update(
            opensta_source_archive_url=url,
            opensta_source_archive_sha256=digest,
            opensta_source_archive_size=len(data),
        )
        self.sign_candidate()
        run = self.launch()
        self.assertEqual(run.returncode, 0, run.stderr)
        audit = gate.load(self.report / "sources/placeopt-opensta-source.json")
        self.assertEqual(audit["source_binding"], "snapshot")
        self.assertEqual((self.report / audit["retained_archive"]).read_bytes(), data)
        packages = gate.load(self.report / "sbom.spdx.json")["packages"]
        opensta = next(p for p in packages if p["SPDXID"] == "SPDXRef-OpenSTA")
        self.assertEqual(opensta["downloadLocation"], url)
        self.assertEqual(opensta["checksums"], [{"algorithm": "SHA256", "checksumValue": digest}])
        self.assertIn(audit["retained_archive"], opensta["sourceInfo"])

    def test_signed_klayout_source(self):
        self.snap["components"]["ecc"].update(
            klayout_source_archive_url=self.base + "/source.tar.gz",
            klayout_source_archive_sha256=ARCHIVE_HASH,
        )
        self.sign_candidate()
        run = self.launch()
        self.assertEqual(run.returncode, 0, run.stderr)
        audit = gate.load(self.report / "sources/klayout-source.json")
        self.assertEqual(audit["source_binding"], "snapshot")
        self.assertEqual(
            gate.sha256(self.report / audit["retained_archive"]),
            ARCHIVE_HASH,
        )

    def test_agent_requires_studio_suite(self):
        del self.snap["suites"]["studio_agent"]
        self.sign_candidate()
        run = self.launch()
        self.assertEqual(run.returncode, 1)
        self.assertIn("missing studio_agent suite", run.stderr)
        self.assertFalse(self.requests)

    def test_invalid_studio_probe(self):
        gate.write(self.root / "probe.json", PROBE | {"frontendAvailable": False})
        run = self.launch()
        self.assertEqual(run.returncode, 1)
        self.assertIn("invalid ecos-agent probe", run.stderr)

    def test_agent_must_expose_version(self):
        gate.write(
            self.root / "probe.json",
            {k: v for k, v in PROBE.items() if k != "agentVersion"},
        )
        run = self.launch()
        self.assertEqual(run.returncode, 1)
        self.assertIn("invalid ecos-agent probe", run.stderr)

    def test_mismatched_agent_version(self):
        gate.write(self.root / "probe.json", PROBE | {"agentVersion": "0.2.0"})
        run = self.launch()
        self.assertEqual(run.returncode, 1)
        self.assertIn("agent version mismatch", run.stderr)

    def test_mismatch_reports_failure_and_explicit_root(self):
        gate.write(self.root / "version.json", VERSION | {"commit": "wrong"})
        run = self.launch("--trust-root", self.root / "root.json")
        self.assertEqual(run.returncode, 1)
        self.assertIn("ecc_commit", run.stderr)
        self.assertFalse(gate.load(self.report / "result.json")["synthesis"])
        for line in (self.root / "calls").read_text().splitlines():
            self.assertIn("--trust-root", json.loads(line))

    def test_invalid_snapshot_and_unsafe_reports(self):
        path = self.site / f"v1/snapshots/{self.digest}.json"
        doc = gate.load(path)
        doc["payload"]["release_tag"] += ".2"
        gate.write(path, doc)
        run = self.launch()
        self.assertEqual(run.returncode, 1)
        self.assertIn("digest mismatch", run.stderr)
        (self.report / "link").symlink_to(path)
        run = self.launch()
        self.assertEqual(run.returncode, 1)
        self.assertIn("unsafe report", run.stderr)
        self.assertFalse((self.root / "calls").exists())


class ResultTests(Fixture):
    def test_failed_replacement_cleans_up_temp_file(self):
        result = self.report / "result.json"
        put(result, b"{}\n")
        argv = ["run-gate.py", "nightly", "v1", HASH, "--report-dir", str(self.report)]
        with (
            patch.object(sys, "argv", argv),
            patch.object(gate, "accept"),
            patch.object(Path, "replace", side_effect=OSError("replace failed")),
            self.assertRaisesRegex(OSError, "replace failed"),
        ):
            gate.main()
        self.assertEqual(list(self.report.iterdir()), [result])
        self.assertEqual(result.read_bytes(), b"{}\n")


class BootstrapTests(Fixture):
    def setUp(self):
        super().setUp()
        workflow = (ROOT / ".github/workflows/build-gcd-gate.yml").read_text()
        self.workflow = workflow
        download, self.verification = workflow.split("      - name: Verify bootstrap")
        self.assertEqual(workflow.count("GH_TOKEN:"), 1)
        self.assertIn("GH_TOKEN:", download.split("- name: Download bootstrap")[1])
        self.assertNotIn("GH_TOKEN", self.verification)
        start = workflow.index("python3 - <<'PY'\n") + len("python3 - <<'PY'\n")
        end = workflow.index("\n          PY\n", start)
        self.script = textwrap.dedent(workflow[start:end])
        execute = workflow.index("./ecosup-linux-x86_64 --version")
        for check in ("sha256sum -c", "readelf -l", "INTERP", "ECOS_TRUST_ROOT:?"):
            self.assertLess(workflow.index(check), start)
        self.assertLess(end, execute)
        self.trust = {"version": 3, "revoked_key_ids": ["old"], "keys": {}}
        for key_id in ("root", "old"):
            secret = subprocess.check_output(
                ["openssl", "genpkey", "-algorithm", "ED25519"],
            )
            public = subprocess.check_output(
                ["openssl", "pkey", "-pubout", "-outform", "DER"], input=secret
            )
            self.trust["keys"][key_id] = {
                "role": "root",
                "public_key": base64.b64encode(public[-32:]).decode(),
            }

    def verify(self, *embedded):
        gate.write(self.root / "trust-root.json", self.trust)
        data = b"\xff{bad prefix" + b"\n".join(
            obj if isinstance(obj, bytes) else json.dumps(obj, sort_keys=True).encode()
            for obj in embedded
        )
        put(self.root / "ecosup-linux-x86_64", data + b"\xff\x00")
        return subprocess.run(
            [sys.executable, "-c", self.script],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_identical_roots_and_openssl(self):
        run = self.verify({"keys": ["unrelated"]}, self.trust, b"\0", self.trust)
        self.assertEqual(run.returncode, 0, run.stderr)
        with patch.dict(os.environ, PATH=str(self.root)):
            run = self.verify(self.trust)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("openssl", run.stderr)

    def test_typed_root_contract(self):
        valid = self.trust
        keys = valid["keys"]
        for root in (
            [],
            *(valid | {"version": v} for v in ("1", -1, True, 1.0, None, 1 << 64)),
            *(valid | {"revoked_key_ids": ids} for ids in ("old", None, [123], [""])),
            *(
                valid | {"keys": value}
                for value in (
                    {},
                    [],
                    {"": keys["root"]},
                    {"root": None},
                    keys | {"old": keys["root"]},
                    keys | {"old": keys["old"] | {"role": "unknown"}},
                    keys | {"old": keys["old"] | {"public_key": 123}},
                    keys | {"old": keys["old"] | {"public": keys["old"]["public_key"]}},
                )
            ),
        ):
            with self.subTest(root=root):
                self.trust = root
                run = self.verify(root)
                self.assertNotEqual(run.returncode, 0)
                self.assertNotIn("Traceback", run.stderr)
        for root in (
            {"keys": keys},
            valid | {"version": 0},
            valid | {"version": (1 << 64) - 1},
        ):
            self.trust = root
            run = self.verify(root)
            self.assertEqual(run.returncode, 0, run.stderr)

    def test_embedded_revocations_roles_and_extra_roots(self):
        changed = json.loads(json.dumps(self.trust))
        changed["keys"]["root"]["role"] = "nightly"
        for stale in (
            self.trust | {"revoked_key_ids": []},
            changed,
            self.trust | {"keys": {"root": self.trust["keys"]["root"]}},
        ):
            for objects in (
                (stale,),
                (self.trust, b"\x00", stale),
                (stale, self.trust),
            ):
                with self.subTest(objects=objects):
                    run = self.verify(*objects)
                    self.assertNotEqual(run.returncode, 0)
                    self.assertIn("different trust root", run.stderr)
        self.assertNotEqual(
            self.verify(self.trust["keys"]["root"]["public_key"].encode()).returncode, 0
        )
        self.assertNotEqual(
            self.verify(
                self.trust,
                b"VFHvsxqFcQQ9uTJ+KQM01Ch1lRAf4NfEzmi0M4Ll4sY=",
            ).returncode,
            0,
        )

    def test_weak_keys(self):
        order_eight = bytes.fromhex(
            "c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac037a"
        )
        # Include both signs for each nonzero x and both y coordinates of order 8.
        y = int.from_bytes(order_eight, "little")
        p = 2**255 - 19
        points = [1, p - 1]
        for coordinate in (0, y, p - y):
            points.extend((coordinate, coordinate | (1 << 255)))
        for point in points:
            raw = point.to_bytes(32, "little")
            with self.subTest(point=raw.hex()):
                self.trust["keys"]["old"]["public_key"] = base64.b64encode(raw).decode()
                run = self.verify(self.trust)
                self.assertNotEqual(run.returncode, 0)
                self.assertIn("Weak Ed25519 point", run.stderr)

    def test_root_expiration(self):
        for expires in (
            "2020-01-01T00:00:00Z",
            "invalid",
            "2099-01-01T00:00:00",
            "2099-02-30T00:00:00Z",
            "2099-01-01T00:00:00+00:99",
            123,
        ):
            self.trust["expires_at"] = expires
            with self.subTest(expires=expires):
                self.assertNotEqual(self.verify(self.trust).returncode, 0)
        for expires in (None, "2099-01-01T00:00:00Z", "2099-01-01T00:00:00.01+08:00"):
            self.trust["expires_at"] = expires
            run = self.verify(self.trust)
            self.assertEqual(run.returncode, 0, run.stderr)

    def test_bootstrap_checksums(self):
        self.assertIn("ref: gh-pages", self.workflow)
        self.assertIn("sparse-checkout: v1/bootstrap", self.workflow)
        self.assertIn("inputs.ecosup_sha256", self.verification)
        script = self.verification[
            self.verification.index("          pages=") : self.verification.index(
                "          readelf"
            )
        ]
        binary = self.root / "ecosup-linux-x86_64"
        put(binary, BODY)
        checksum = binary.with_suffix(".sha256")
        pages = self.root / "gh-pages/v1/bootstrap" / checksum.name
        for release, git, pin, ok in (
            (HASH, HASH, "", True),
            (HASH, HASH, HASH, True),
            ("a" * 64, HASH, "", False),
            (HASH, "a" * 64, "", False),
            (HASH, HASH, "a" * 64, False),
            (HASH, HASH, HASH.upper(), False),
            (HASH, HASH, "bad", False),
        ):
            for path, digest in ((checksum, release), (pages, git)):
                put(path, f"{digest}  {binary.name}\n".encode())
            run = subprocess.run(
                ["bash", "-euc", script],
                check=False,
                cwd=self.root,
                capture_output=True,
                env=dict(
                    os.environ,
                    GITHUB_WORKSPACE=str(self.root),
                    PINNED_SHA256=pin,
                ),
            )
            with self.subTest(release=release, git=git, pin=pin):
                self.assertEqual(run.returncode == 0, ok, run.stderr)

    def test_runtime_trust_domain(self):
        self.trust["keys"]["root"]["role"] = "mirrors"
        # UTF-16 sorts the surrogate pair before the BMP private-use key.
        self.trust["extra"] = {"\ue000": 1, "\U00010000": 2}
        run = self.verify(self.trust)
        self.assertEqual(run.returncode, 0, run.stderr)
        domain = run.stdout.strip()
        ordered = (
            envelope.canonical(self.trust)
            .decode()
            .replace('"\ue000":1,"\U00010000":2', '"\U00010000":2,"\ue000":1')
        )
        self.assertEqual(domain, hashlib.sha256(ordered.encode()).hexdigest())
        script = self.verification[
            self.verification.index("          isolated=") : self.verification.index(
                "      - uses: docker/setup-buildx"
            )
        ]
        binary = self.root / "ecosup-linux-x86_64"
        rejected = "SIGNATURE_INVALID: missing valid mirrors signature"
        serde_error = 'invalid type: string "missing valid mirrors signature", expected u64'
        for locks, code, message, status, ok in (
            ([domain], "SIGNATURE_INVALID", rejected, 1, True),
            ([domain], "SIGNATURE_INVALID", serde_error, 1, False),
            ([domain], "SIGNATURE_INVALID", None, 1, False),
            ([], "SIGNATURE_INVALID", rejected, 1, False),
            (["wrong"], "SIGNATURE_INVALID", rejected, 1, False),
            ([domain, "other"], "SIGNATURE_INVALID", rejected, 1, False),
            ([domain], "OTHER", rejected, 1, False),
            ([domain], "SIGNATURE_INVALID", rejected, 0, False),
        ):
            binary.write_text(f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
assert 'GH_TOKEN' not in os.environ
assert all(os.environ[k].startswith(os.environ['HOME'] + '/') for k in
           ('ECOS_HOME','XDG_CACHE_HOME','XDG_CONFIG_HOME','XDG_DATA_HOME','XDG_STATE_HOME'))
if sys.argv[1:] == ['--version']:
    sys.exit(0)
assert sys.argv[1:4] == ['--offline', '--json', 'verify-manifest']
doc = json.loads(Path(sys.argv[4]).read_text())
assert doc['kind'] == 'mirrors' and doc['schema_version'] == 1
assert doc['signatures'][0]['key_id'] == 'root'
folder = Path(os.environ['ECOS_HOME']) / 'state/locks'
folder.mkdir(parents=True)
for name in {locks!r}:
    (folder / ('trust-' + name + '.lock')).touch()
print(json.dumps(dict(event="error", code={code!r}, message={message!r})))
sys.exit({status})
""")
            run = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", script],
                check=False,
                cwd=self.root,
                capture_output=True,
                env=dict(
                    os.environ,
                    expected_domain=domain,
                    GH_TOKEN="sentinel",
                    TMPDIR=str(self.root),
                ),
            )
            with self.subTest(locks=locks, code=code, message=message, status=status):
                self.assertEqual(run.returncode == 0, ok, run.stderr)

    def test_invalid_ed25519_points_including_revoked_keys(self):
        for y in (2, 2**255 - 19, (1 << 255) | 1):
            with self.subTest(y=y):
                self.trust["keys"]["old"]["public_key"] = base64.b64encode(
                    y.to_bytes(32, "little")
                ).decode()
                run = self.verify(self.trust)
                self.assertNotEqual(run.returncode, 0)
                self.assertIn("Ed25519 point", run.stderr)
        for invalid in ("A" * 42 + "B=", base64.b64encode(b"x" * 31).decode()):
            self.trust["keys"]["root"]["public_key"] = invalid
            run = self.verify(self.trust)
            self.assertNotEqual(run.returncode, 0)
            self.assertIn("Invalid Ed25519 key", run.stderr)


class ImageContracts(unittest.TestCase):
    def test_runtime_and_workflow(self):
        dockerfile = SCRIPT.with_name("Dockerfile").read_text()
        self.assertRegex(dockerfile, r"(?s)apt-get install .*?\bperl\b.*?&&")
        for token in (
            "/usr/bin/perl",
            "-MFindBin",
            "-MPod::Usage",
            "print $^V",
            'status["perl"]',
        ):
            self.assertIn(token, SCRIPT.read_text())
        for token in (
            "FROM ubuntu:24.04",
            "libfontconfig1",
            "binutils",
            "sha256sum -c",
            "INTERP",
            'ENTRYPOINT ["/usr/bin/python3", "/usr/bin/ecos-gcd-gate"]',
        ):
            self.assertIn(token, dockerfile)
        workflow = (ROOT / ".github/workflows/build-gcd-gate.yml").read_text()
        for token in (
            "--self-check",
            '--user "$(id -u):$(id -g)"',
            "--security-opt=no-new-privileges",
            "--cap-drop=ALL",
            "ECOS_TRUST_ROOT",
            "GCD_GATE_IMAGE=",
            "pinned_image",
            "gh release download ecosup-bootstrap",
            'rm -rf "$context" && mkdir -p "$context"',
            "^[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]=$",
            '["mirrors", "nightly", "root", "stable"]',
            "provenance: false",
        ):
            self.assertIn(token, workflow)
        for path in (
            "nix/_sources/generated.json",
            "nix/toolchain.toml",
            "templates/",
            "README.md",
        ):
            self.assertNotIn(path, dockerfile + workflow + SCRIPT.read_text())
