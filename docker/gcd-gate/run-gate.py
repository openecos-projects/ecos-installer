#!/usr/bin/python3
"""Install a signed candidate and collect independent GCD release evidence."""

import argparse
import ast
import ctypes
import email.parser
import email.policy
import glob
import gzip
import hashlib
import io
import ipaddress
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import tokenize
from collections import deque
from datetime import datetime, timezone
from http.client import HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
)

import tomllib

SHA = re.compile("[0-9a-f]{64}")
GIT_COMMIT = re.compile("[0-9a-fA-F]{40}")
NAME = r"[a-zA-Z0-9][a-zA-Z0-9._+-]*"
GATES = (
    "synthesis",
    "read_slang",
    "abc",
    "placement",
    "cts",
    "routing",
    "rcx",
    "sta",
    "kepler_lec",
    "harden_gds_merge",
    "kepler_dependencies_audit",
    "klayout_gpl_audit",
    "placeopt_opensta_gpl_audit",
)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def unique_object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate JSON field")
    return result


def invalid_constant(value):
    raise ValueError(f"invalid JSON number {value}")


def decode(data):
    return json.loads(
        data,
        object_pairs_hook=unique_object,
        parse_constant=invalid_constant,
    )


def load(path):
    return decode(path.read_bytes())


def write_bytes_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    require(not path.parent.is_symlink() and not path.is_symlink(), f"unsafe report path {path}")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            file.write(data)
        os.chmod(temporary, 0o644)
        temporary.replace(path)
    except BaseException:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        raise


def write(path, data):
    write_bytes_atomic(path, (json.dumps(data, indent=2, allow_nan=False) + "\n").encode("utf-8"))


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def environment():
    env = os.environ.copy()
    for key, directory in (
        ("HOME", "home"),
        ("XDG_DATA_HOME", "data"),
        ("XDG_CACHE_HOME", "cache"),
        ("XDG_STATE_HOME", "state"),
        ("XDG_CONFIG_HOME", "config"),
    ):
        Path(env.setdefault(key, "/tmp/" + directory)).mkdir(
            parents=True,
            exist_ok=True,
        )
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "ECOS_HOME"):
        env.pop(key, None)
        env.pop(key.lower(), None)
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost"
    return env


def self_check(env):
    require(os.getuid() != 0, "run the gate as a non-root user")
    status = {}
    for name in ("ecosup", "readelf"):
        output = subprocess.check_output(
            [f"/usr/bin/{name}", "--version"],
            env=env,
            text=True,
        )
        status[name] = output.splitlines()[0]
    status["perl"] = subprocess.check_output(
        ["/usr/bin/perl", "-MFindBin", "-MPod::Usage", "-e", "print $^V"],
        env=env,
        text=True,
    ).strip()
    require(status["perl"], "missing Perl version")
    require(load(Path("/etc/ecos/trust-root.json"))["keys"], "empty trust root")
    ctypes.CDLL("libfontconfig.so.1")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
    print(json.dumps(dict(status, ok=True, uid=os.getuid())))


def control_file(candidate, path):
    require(
        re.fullmatch(
            r"/v1/(mirrors|channels/[\w-]+|snapshots/[a-f0-9]{64})\.json",
            path,
        ),
        "invalid control path",
    )
    require(not candidate.is_symlink(), f"unsafe candidate directory {candidate}")
    root = candidate.resolve(strict=True)
    file = root / path[1:]
    require(
        not file.is_symlink() and file.resolve(strict=True) == file and file.is_file(),
        f"unsafe control file {file}",
    )
    return file


def candidate_snapshot(args):
    require(args.channel in ("alpha", "nightly"), "invalid channel")
    require(re.fullmatch(NAME, args.release_tag), "invalid release tag")
    require(SHA.fullmatch(args.snapshot_digest), "invalid snapshot digest")
    site = args.candidate_dir
    control_file(site, "/v1/mirrors.json")
    control_file(site, f"/v1/channels/{args.channel}.json")
    path = control_file(site, f"/v1/snapshots/{args.snapshot_digest}.json")
    snap = load(path)["payload"]
    canonical = json.dumps(
        snap, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    require(
        hashlib.sha256(canonical.encode()).hexdigest() == args.snapshot_digest,
        "snapshot digest mismatch",
    )
    require(
        snap["channel"] == args.channel and snap["release_tag"] == args.release_tag,
        "snapshot channel or tag mismatch",
    )
    return snap


def registrable_domain(host):
    # Avoid guessing public suffixes (e.g. co.uk, github.io) from label counts.
    try:
        psl = ctypes.CDLL("libpsl.so.5")
    except OSError:
        # Minimal images may lack libpsl. Only expand known mirror domains.
        for domain in ("openecos.com", "github.com"):
            if host == domain or host.endswith("." + domain):
                return domain
        return None
    psl.psl_builtin.restype = ctypes.c_void_p
    psl.psl_registrable_domain.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    psl.psl_registrable_domain.restype = ctypes.c_char_p
    context = psl.psl_builtin()
    return psl.psl_registrable_domain(context, host.encode()) if context else None


class PinnedHTTPS(HTTPSHandler):
    """Connect only to validated addresses, retaining the hostname for TLS."""

    def https_open(self, req):
        def connect(address, timeout, source_address):
            for ip in req.addresses:
                try:
                    return socket.create_connection(
                        (ip, address[1]),
                        timeout,
                        source_address,
                    )
                except OSError as exc:
                    last_error = exc
            raise last_error

        def connection(*args, **kwargs):
            conn = HTTPSConnection(*args, **kwargs)
            conn._create_connection = connect
            return conn

        return self.do_open(connection, req, context=self._context)


class StaticRedirects(HTTPRedirectHandler):
    """Apply the static origin policy before connecting, including on redirects."""

    def __init__(self, loopback=False, allowed_hosts=(), max_redirects=5):
        self.loopback = loopback
        self.allowed_hosts = {host.lower().rstrip(".") for host in allowed_hosts}
        self.max_redirects = max_redirects

    def validate(self, url, origin_host=None):
        parsed = urlsplit(url)
        host = (parsed.hostname or "").rstrip(".")
        local = self.loopback and (parsed.scheme, parsed.hostname) == (
            "http",
            "127.0.0.1",
        )
        require(
            (parsed.scheme == "https" or local)
            and host
            and host != "api.github.com"
            and parsed.username is None
            and parsed.password is None
            and not re.search(r"[\s\x00-\x1f\x7f]", url)
            and not re.search(r"[\\%]", parsed.netloc)
            and parsed.port != 0,
            "expected static HTTPS upstream",
        )
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            literal = None
        if origin_host is None and self.allowed_hosts:
            require(host in self.allowed_hosts, "unauthorized upstream host")
        if origin_host and host not in self.allowed_hosts:
            domain = None if literal else registrable_domain(host)
            asset_host = host.endswith(".githubusercontent.com")
            github_asset = origin_host == "github.com" and asset_host
            domains = {registrable_domain(h) for h in self.allowed_hosts}
            require(
                github_asset or (domain and domain in domains),
                "unauthorized redirect host",
            )
        if local:
            return [host]
        addresses = (
            [str(literal)]
            if literal
            else [
                info[4][0]
                for info in socket.getaddrinfo(
                    host,
                    parsed.port or 443,
                    type=socket.SOCK_STREAM,
                )
            ]
        )
        require(addresses, "no upstream addresses")
        for address in addresses:
            ip = ipaddress.ip_address(address)
            require(
                ip.is_global
                and not ip.is_multicast
                and not ip.is_reserved
                and not getattr(ip, "is_site_local", False),
                "non-public upstream",
            )
        return addresses

    def request(self, url, headers):
        req = Request(url, headers=headers)
        req.addresses = self.validate(url)
        return req

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        hops = getattr(req, "redirect_hops", 0) + 1
        require(hops <= self.max_redirects, "too many redirects")
        origin = urlsplit(req.full_url)
        require(
            origin.scheme != "https" or urlsplit(newurl).scheme == "https",
            "HTTPS downgrade",
        )
        addresses = self.validate(newurl, origin.hostname.rstrip("."))
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        redirected.redirect_hops = hops
        redirected.addresses = addresses
        return redirected


def static_opener(policy):
    return build_opener(ProxyHandler({}), PinnedHTTPS(), policy).open


class CandidateMirrorServer(ThreadingHTTPServer):
    def __init__(self, candidate, snap, allow_insecure_upstream=False):
        self.candidate = candidate.absolute()
        mirrors_doc = load(control_file(self.candidate, "/v1/mirrors.json"))["payload"]
        mirrors = mirrors_doc["mirrors"]
        active_routes = {}
        for region in mirrors_doc["regions"].values():
            for mid in region["data_plane"]:
                route = mirrors.get(mid)
                if route and route["enabled"] is True and route["weight"] > 0:
                    active_routes[mid] = route
        order = os.getenv("ECOS_GATE_MIRROR_ORDER") or "global-github,cn-oss"
        priority = [mid.strip() for mid in order.split(",")]
        self.objects = {}
        for component in snap["components"].values():
            digest, name = component["archive_sha256"], component["archive_name"]
            require(
                SHA.fullmatch(digest) and re.fullmatch(NAME, name),
                "invalid object identity",
            )
            sources = {}
            for entry in component["mirrors"]:
                mid = entry.get("mirror_id")
                if mid not in active_routes:
                    continue
                route = active_routes[mid]
                template = route.get("object_path", "v1/objects/sha256/{sha256}/{name}")
                key = template.format(sha256=digest, name=name).lstrip("/")
                expected = route["base_url"].rstrip("/") + "/" + key
                if (
                    entry.get("url") == expected
                    and digest in key
                    and key.endswith("/" + name)
                    and all(segment(part) for part in key.split("/"))
                    and not re.search(r"[?#%]", key)
                ):
                    sources[mid] = expected
            ordered = dict.fromkeys([*priority, *sources])
            urls = [sources[mid] for mid in ordered if mid in sources]
            self.objects[digest, name] = urls
        hosts = {urlsplit(r["base_url"]).hostname for r in active_routes.values()}
        self.policy = StaticRedirects(allow_insecure_upstream, hosts)
        self.urlopen = static_opener(self.policy)
        super().__init__(("127.0.0.1", 0), CandidateHandler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        self.thread = threading.Thread(
            target=self.serve_forever,
            args=(0.05,),
            daemon=True,
        )

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.shutdown()
        self.thread.join()
        self.server_close()


class CandidateHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = unquote(self.path)
        obj = re.fullmatch(rf"/v1/objects/sha256/([a-f0-9]{{64}})/({NAME})", path)
        if obj:
            urls = self.server.objects.get(obj.groups())
            if urls is None:
                self.send_error(404)
            else:
                self.proxy(urls)
            return
        try:
            control = control_file(self.server.candidate, path)
            data = control.read_bytes()
        except (ValueError, OSError, RuntimeError):
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def proxy(self, urls):
        headers = {"User-Agent": "ecos-installer/1.0", "Accept-Encoding": "identity"}
        if "Range" in self.headers:
            headers["Range"] = self.headers["Range"]
        for url in urls:
            try:
                request = self.server.policy.request(url, headers)
                response = self.server.urlopen(request, timeout=10)
            except (ValueError, OSError, HTTPException) as exc:
                if isinstance(exc, HTTPError):
                    exc.close()
                self.log_error("Upstream unavailable: %s", exc)
                continue
            with response:
                fields = response.headers
                length = fields.get("Content-Length")
                if (
                    response.status not in (200, 206)
                    or fields.get_content_type() == "text/html"
                    or fields.get("Content-Encoding", "identity").lower() != "identity"
                    or (length is not None and not length.isdigit())
                    or (response.status == 206 and not fields.get("Content-Range"))
                ):
                    continue
                # Never append a second source to an already-started download.
                self.send_response(response.status)
                self.send_header("Content-Type", "application/octet-stream")
                if "Content-Length" in fields:
                    self.send_header("Content-Length", fields["Content-Length"])
                if response.status == 206:
                    self.send_header("Content-Range", fields["Content-Range"])
                self.end_headers()
                shutil.copyfileobj(response, self.wfile, length=64 * 1024)
                return
        self.send_error(502, "No usable upstream for declared object")


class Ecosup:
    def __init__(self, args, env):
        self.env = env
        self.binary = args.ecosup_bin
        self.trust = ["--trust-root", args.trust_root] if args.trust_root else []

    def run(self, *args, mirror=None, capture=False, cwd=None):
        mode = ["--mirror", mirror] if mirror else ["--offline"]
        return subprocess.run(
            [self.binary, *mode, *self.trust, *args],
            env=self.env,
            check=True,
            cwd=cwd,
            stdout=subprocess.PIPE if capture else None,
        ).stdout

    def execute(self, *args, profile="cli", **kwargs):
        return self.run("exec", "--profile", profile, "--", *args, **kwargs)


def valid_string(value):
    return isinstance(value, str) and bool(value)


def string_list(value):
    return isinstance(value, list) and all(map(valid_string, value))


def validate_probe(probe):
    strings = {"agentVersion", "contractVersion", "serverName"}
    optional = {"eccVersion", "eccFeVersion"}
    arrays = {
        "protocolVersions",
        "profiles",
        "tools",
        "missingCapabilities",
        "frontendOperations",
    }
    revisions = {"schemaVersion", "contractMajor"}
    fields = (
        revisions
        | strings
        | optional
        | arrays
        | {
            "contractDigest",
            "backendAvailable",
            "frontendAvailable",
            "cloudProxyAvailable",
        }
    )

    require(
        isinstance(probe, dict)
        and fields <= probe.keys() <= fields | {"placeoptAvailable", "placeoptVersion"}
        and (
            "placeoptAvailable" not in probe
            or (type(probe["placeoptAvailable"]) is bool and probe["placeoptAvailable"] is True)
        )
        and (probe.get("placeoptVersion") is None or valid_string(probe["placeoptVersion"]))
        and all(type(probe[k]) is int and probe[k] == 1 for k in revisions)
        and all(valid_string(probe[k]) for k in strings)
        and all(probe[k] is None or valid_string(probe[k]) for k in optional)
        and all(string_list(probe[k]) for k in arrays)
        and probe["serverName"] == "ecc-mcp"
        and valid_string(probe["contractDigest"])
        and SHA.fullmatch(probe["contractDigest"])
        and probe["backendAvailable"] is True
        and probe["frontendAvailable"] is True
        and type(probe["cloudProxyAvailable"]) is bool,
        "invalid ecos-agent probe",
    )


def measure_agent(execute):
    output = execute("ecos-agent", "probe", "--json", profile="studio", capture=True)
    require(len(output) < 16384, "oversized ecos-agent probe")
    probe = decode(output)
    validate_probe(probe)
    return probe


def build_compatibility(snap, version, verification, probe=None):
    protocols = {
        "schema_version": 2,
        "cli_protocol_version": 2,
        "workspace_schema_version": 3,
    }
    strings = {"version", "commit", "pdk_schema"}
    require(
        isinstance(version, dict)
        and version.keys() == protocols.keys() | strings | {"supported_pdk_profiles"},
        "invalid ECC ADR-D7 fields",
    )
    for key, expected in protocols.items():
        require(
            type(version[key]) is int and version[key] == expected,
            f"invalid ECC {key}",
        )
    for key in strings:
        require(isinstance(version[key], str) and version[key], f"empty ECC {key}")
    profiles = version["supported_pdk_profiles"]
    require(
        profiles and string_list(profiles),
        "invalid supported PDK profiles",
    )
    profiles = profiles.copy()
    if isinstance(verification, list):
        records = (r for r in verification if isinstance(r, dict))
        verification = next(
            (r for r in records if r.get("pdk") == "verify"),
            {},
        )
    require(
        isinstance(verification, dict) and verification.get("status") == "pass",
        "PDK verification failed",
    )
    default = verification.get("detected_pdk_profile")
    require(
        default == "ics55-9t-standard" and default in profiles,
        "incorrect active PDK profile",
    )
    ccs_fields = {"detected_pdk_extensions", "available_ccs_packages"}
    for field in ccs_fields & verification.keys():
        values = verification[field]
        require(
            isinstance(values, list) and all(isinstance(x, str) for x in values),
            f"invalid {field}",
        )
    ccs = "ics55-9t-ccs"
    if ccs in profiles:
        require(ccs_fields <= verification.keys(), "missing CCS verification")
    if (
        ccs in snap.get("pdk_profiles", {})
        and ccs not in profiles
        and ccs_fields <= verification.keys()
    ):
        profiles.append(ccs)
    measured = {
        "ecc_version": version["version"],
        "ecc_commit": version["commit"],
        "cli_protocol_version": version["cli_protocol_version"],
        "workspace_schema_version": version["workspace_schema_version"],
        "pdk_schema": version["pdk_schema"],
        "default_pdk_profile": default,
        "pdk_supported_profiles": profiles,
    }
    if "ecos-agent" in snap.get("components", {}):
        validate_probe(probe)
        agent_version = probe["agentVersion"]
        require(
            agent_version == snap["components"]["ecos-agent"]["version"],
            "agent version mismatch",
        )
        ecc_version = version["version"]
        require(
            probe["eccVersion"] in (ecc_version, f"ecc {ecc_version}"),
            "agent ECC version mismatch",
        )
        measured.update(
            ecos_agent_version=agent_version,
            ecos_agent_contract_major=probe["contractMajor"],
        )
    for field, value in measured.items():
        require(
            type(snap["compatibility"].get(field)) is type(value)
            and snap["compatibility"][field] == value,
            f"compatibility mismatch: {field}",
        )
    return measured


def positive(value):
    return type(value) is int and value > 0


def nonempty(path):
    if path.is_symlink() or not path.is_file() or not path.stat().st_size:
        return False
    if path.suffix == ".gz":
        with gzip.open(path) as stream:
            if not stream.read(1):
                return False
            while stream.read(65536):
                pass  # Read through the trailer to check CRC and length.
    return True


def artifact(directory, suffix):
    for path in sorted((directory / "output").iterdir()):
        if path.name.endswith((suffix, suffix + ".gz")) and contained_file(
            path,
            directory,
        ):
            return path
    raise ValueError(f"missing or empty {suffix} in {directory}")


def evidence(directory, pattern="*"):
    for file in directory.rglob(pattern):
        if nonempty(file):
            return file
    raise ValueError(f"no non-empty {pattern} in {directory}")


def synthesis_stats(directory):
    path = directory / "feature/synthesis_stat.json"
    if not path.exists():
        path = directory / "report/synthesis_stat.json"
    stats = load(path)
    return [stats.get("design", {}), *stats.get("modules", {}).values()]


def step_output(directory, step_name, ext, project=None, kind=None):
    label = kind or ext
    design = None
    if project is not None:
        manifest = project / "project.json"
        config = project / "ecc.toml"
        if manifest.is_file():
            design = load(manifest).get("design_name")
        if design is None and config.is_file():
            with config.open("rb") as stream:
                design = tomllib.load(stream).get("design", {}).get("name")

    output = directory / "output"
    suffixes = (f"_{step_name}{ext}.gz", f"_{step_name}{ext}")
    if design is not None:
        require(segment(design), "invalid project design name")
        for suffix in suffixes:
            path = output / (design + suffix)
            if contained_file(path, directory):
                return path
        raise ValueError(f"missing {design} {step_name} {label}")

    matches = [path for path in output.iterdir() if path.name.endswith(suffixes)]
    require(
        len(matches) == 1 and contained_file(matches[0], directory),
        f"expected one {step_name} {label}",
    )
    return matches[0]


def step_netlist(directory, step_name, project=None):
    return step_output(directory, step_name, ".v", project, kind="netlist")


def synthesis(directory, project=None):
    netlist = step_netlist(directory, "synthesis", project)
    counts = (s.get("num_cells") for s in synthesis_stats(directory))
    cells = [count for count in counts if positive(count)]
    require(cells, "missing synthesized cells")
    return {"netlist": netlist.name, "num_cells": max(cells)}


def abc(directory, execute):
    with (directory / "log/synthesis.log").open(errors="replace") as log:
        require(
            any(re.search(r"ABC RESULTS:|Executing ABC\.|ABC:", line) for line in log),
            "missing ABC log evidence",
        )
    mapped = {
        name
        for stats in synthesis_stats(directory)
        for name, count in stats.get("num_cells_by_type", {}).items()
        if positive(count)
        and not name.lstrip("\\").startswith("$")
        and re.search(
            r"ics(?:prout)?55|(?:N?AND|N?OR|XOR|XNOR|DFF|SDFF|INV|BUF|MUX|AOI|OAI)\w*\d",
            name,
            re.IGNORECASE,
        )
    }
    require(mapped, "no mapped standard cells")
    execute("yosys-abc", "-c", "version")
    return {"mapped_cell_types": len(mapped), "example": min(mapped)}


def read_slang(project, execute):
    require(nonempty(project / "rtl/gcd.v"), "missing GCD RTL")
    work = project.parent / "slang"
    work.mkdir()
    shutil.copyfile(project / "rtl/gcd.v", work / "gcd.v")
    script = work / "check.tcl"
    script.write_text("""yosys -import
if {[llength [info commands read_slang]] == 0} {
  if {[catch {yosys plugin -i slang}]} { yosys plugin -i read_slang }
}
yosys read_slang --top gcd --compat=vcs --keep-hierarchy +define+SYNTHESIS --allow-use-before-declare --ignore-timing gcd.v
yosys hierarchy -check -top gcd
yosys proc
yosys opt
yosys check -assert
yosys stat
yosys write_verilog -noattr gcd_slang.v
""")
    execute("yosys", "-c", script, cwd=work)
    netlist = work / "gcd_slang.v"
    require(
        nonempty(netlist) and re.search(rb"\bmodule\s+\\?gcd\b", netlist.read_bytes()),
        "missing synthesized read_slang gcd module",
    )
    return {"netlist_sha256": sha256(netlist)}


def placeopt_stage(directory, step_name, step_record, project=None):
    require(step_record.get("tool") == "placeopt", f"{step_name} requires placeopt")
    require(not (directory / "log").is_symlink(), f"unsafe {step_name} log directory")
    def_file = step_output(directory, step_name, ".def", project, kind="DEF")
    netlist_file = step_netlist(directory, step_name, project)
    def_stem = def_file.name.removesuffix(".gz").removesuffix(f"_{step_name}.def")
    netlist_stem = netlist_file.name.removesuffix(".gz").removesuffix(f"_{step_name}.v")
    require(def_stem == netlist_stem, f"{step_name} DEF and netlist design mismatch")
    return {
        "tool": "placeopt",
        "def": def_file.name,
        "netlist": netlist_file.name,
        "log": evidence(directory / "log").name,
    }


def segment(value):
    return (
        isinstance(value, str)
        and value not in ("", ".", "..")
        and not re.search(r"[/\\\x00]", value)
    )


def contained_file(path, root):
    return (
        not path.is_symlink()
        and path.is_file()
        and path.resolve(strict=True).is_relative_to(root.resolve(strict=True))
        and nonempty(path)
    )


def corner_summary(path, kind):
    doc = load(path)
    require(
        isinstance(doc, dict)
        and type(doc.get("schema_version")) is int
        and doc["schema_version"] == 1
        and isinstance(doc.get("corners"), list)
        and doc["corners"],
        f"invalid {kind} corners",
    )
    return doc


def step_config(directory, kind):
    workspace = directory.parent
    path = workspace / f"config/{kind}_ecc.json"
    require(contained_file(path, workspace), f"missing {kind} config")
    data = load(path)
    require(isinstance(data, dict), f"invalid {kind} config")
    return data


def temperature_token(value):
    try:
        numeric = float(value)
        if numeric.is_integer():
            value = int(numeric)
    except (TypeError, ValueError):
        pass
    return str(value).replace("-", "m").replace(".", "p")


def safe_dir_name(name):
    value = "".join(c if c.isalnum() or c in "-_." else "_" for c in name.strip())
    if set(value) == {"."}:
        return value.replace(".", "_")
    return value or "unknown"


def configured_sta_corners(config):
    liberty = {
        row["corner"]: row.get("temperature")
        for row in config.get("liberty", [])
        if isinstance(row, dict) and isinstance(row.get("corner"), str)
    }
    labels = set()
    for group in config.get("signoff", []):
        if not isinstance(group, dict):
            continue
        for name, rcx_names in group.items():
            if name not in liberty:
                continue
            prefix = safe_dir_name(f"{name}_{temperature_token(liberty[name])}")
            if isinstance(rcx_names, str):
                rcx_names = [rcx_names]
            if isinstance(rcx_names, list):
                for rc in rcx_names:
                    if isinstance(rc, str):
                        labels.add(f"{prefix}/{safe_dir_name(rc)}")
    require(labels, "no configured STA corners")
    return labels


STA_REPORTS = (
    "qor_summary.rpt",
    "timing_max_in2out.rpt",
    "timing_max_in2reg.rpt",
    "timing_max_reg2out.rpt",
    "timing_max_reg2reg.rpt",
)


def finite(n):
    return type(n) is int or (type(n) is float and math.isfinite(n))


def valid_sta_qor(data):
    if not isinstance(data, dict) or not isinstance(data.get("path_groups"), list):
        return False
    summary = data.get("summary")
    if not isinstance(summary, dict):
        return False
    for kind in ("setup", "hold"):
        metrics = summary.get(kind)
        if not isinstance(metrics, dict) or not all(
            finite(metrics.get(k)) for k in ("wns", "tns", "nvp")
        ):
            return False
        count = metrics["nvp"]
        if count < 0 or count != int(count):
            return False
    frequency = summary["setup"].get("frequency_mhz")
    return frequency is None or (finite(frequency) and frequency > 0)


def valid_sta_timing_paths(data, label):
    if not (
        isinstance(data, dict)
        and type(data.get("schema_version")) is int
        and data["schema_version"] == 1
        and data.get("corner") == label
        and type(data.get("path_limit")) is int
        and data["path_limit"] >= 0
        and isinstance(data.get("paths"), list)
    ):
        return False
    strings = (
        "path_id",
        "path_group",
        "start_point",
        "end_point",
        "launch_clock",
        "capture_clock",
        "check_type",
    )
    delays = (
        "arrival_ns",
        "required_ns",
        "cppr_ns",
        "launch_clock_network_delay_ns",
        "capture_clock_network_delay_ns",
    )

    def optional_numbers(record, fields):
        return all(record.get(k) is None or finite(record[k]) for k in fields)

    seen = set()
    for path in data["paths"]:
        if not (
            isinstance(path, dict)
            and path.get("analysis_type") in ("setup", "hold")
            and all(valid_string(path.get(k)) for k in strings)
            and path["path_id"] not in seen
            and finite(path.get("slack_ns"))
            and optional_numbers(path, delays)
            and isinstance(path.get("stages"), list)
        ):
            return False
        seen.add(path["path_id"])
        for stage in path["stages"]:
            if not (
                isinstance(stage, dict)
                and all(
                    isinstance(stage.get(k), str)
                    for k in ("kind", "pin", "instance", "cell", "transition")
                )
                and optional_numbers(stage, ("incremental_delay_ns", "arrival_ns"))
            ):
                return False
    return True


def sta(directory):
    configured = configured_sta_corners(step_config(directory, "sta"))
    feature, report = directory / "feature", directory / "report"
    published = feature / "sta_published_corners.json"
    for base in (feature, report):
        require(not base.is_symlink(), f"invalid STA directory {base}")
    require(
        contained_file(published, feature),
        "invalid STA publication",
    )
    corners = corner_summary(published, "STA")["corners"]
    seen = set()
    for label in corners:
        parts = label.split("/") if isinstance(label, str) else []
        require(
            len(parts) == 2 and all(map(segment, parts)) and label not in seen,
            "invalid STA corner",
        )
        seen.add(label)
    require(
        configured <= seen,
        f"missing configured STA corners {configured.difference(corners)}",
    )
    verified = {}
    for label in corners:
        for base in (feature, report):
            folder = base / label
            require(
                not folder.is_symlink() and not folder.parent.is_symlink(),
                f"invalid STA directory {label}",
            )
        qor = feature / label / "qor_summary.json"
        require(
            contained_file(qor, feature) and valid_sta_qor(load(qor)),
            f"invalid STA QoR {label}",
        )
        timing = feature / label / "timing_paths.json"
        require(
            contained_file(timing, feature) and valid_sta_timing_paths(load(timing), label),
            f"invalid STA timing paths {label}",
        )
        verified[label] = []
        for name in STA_REPORTS:
            proof = report / label / name
            require(contained_file(proof, report), f"missing STA report {label}/{name}")
            verified[label].append(str(proof.relative_to(report)))
    return {"corners": len(corners), "reports": verified}


def spef_logical_stem(name):
    return name.removesuffix(".gz").removesuffix(".spef")


def configured_rcx_corners(config):
    tokens = set()
    for row in config.get("corners", []):
        require(
            isinstance(row, dict) and segment(row.get("name")),
            "invalid RCX corner",
        )
        temps = row.get("temperature")
        require(isinstance(temps, list) and temps, "invalid RCX temperatures")
        for temp in temps:
            token = f"{row['name']}_{temperature_token(temp)}C"
            require(segment(token) and token not in tokens, "invalid RCX corner token")
            tokens.add(token)
    require(tokens, "no configured RCX corners")
    return tokens


SPEF_UNITS = {
    "*C_UNIT": {
        "F": 1e15,
        "MF": 1e12,
        "UF": 1e9,
        "NF": 1e6,
        "PF": 1e3,
        "FF": 1.0,
        "AF": 1e-3,
    },
    "*R_UNIT": {"OHM": 1.0, "KOHM": 1e3, "MOHM": 1e6},
}


def spef_value(token, scale=1.0):
    value = float(token)
    require(value >= 0 and math.isfinite(value * scale), f"invalid SPEF value {token}")
    return value * scale


def check_spef(path, design):
    """Read through the gzip trailer, keeping only per-corner electrical totals."""
    require(path.is_file() and not path.is_symlink(), f"invalid SPEF {path}")
    header = named = False
    scales = {}
    section = None
    nets = ground_count = coupling_count = resistance_count = 0
    ground = coupling = resistance = 0.0
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as stream:
        for line in stream:
            tokens = line.split()
            if not tokens:
                continue
            directive = tokens[0]
            if directive == "*SPEF":
                require(not header and len(tokens) >= 2, "invalid SPEF headers")
                header = True
            elif directive == "*DESIGN":
                require(
                    not named and len(tokens) == 2 and tokens[1] in (design, f'"{design}"'),
                    f"invalid SPEF design in {path}",
                )
                named = True
            elif directive in SPEF_UNITS:
                require(len(tokens) == 3 and directive not in scales, "invalid SPEF unit")
                unit = SPEF_UNITS[directive].get(tokens[2].upper())
                require(unit is not None, "unknown SPEF unit")
                scales[directive] = spef_value(tokens[1], unit)
                require(scales[directive] > 0, "invalid SPEF scale")
            elif directive == "*D_NET":
                require(
                    header and named and scales.keys() == SPEF_UNITS.keys(),
                    "invalid SPEF headers",
                )
                require(section is None and len(tokens) == 3, "invalid SPEF *D_NET")
                spef_value(tokens[2], scales["*C_UNIT"])
                nets += 1
                section = "*D_NET"
            elif directive in ("*CAP", "*RES"):
                require(
                    len(tokens) == 1
                    and (section == "*D_NET" or (section == "*CAP" and directive == "*RES")),
                    f"invalid SPEF {directive}",
                )
                section = directive
            elif directive == "*END":
                require(section is not None and len(tokens) == 1, "invalid SPEF *END")
                section = None
            elif section == "*CAP":
                require(
                    len(tokens) in (3, 4) and directive.isdecimal(),
                    "invalid SPEF *CAP entry",
                )
                value = spef_value(tokens[-1], scales["*C_UNIT"])
                if len(tokens) == 3:
                    ground += value
                    ground_count += 1
                else:
                    coupling += value
                    coupling_count += 1
            elif section == "*RES":
                require(
                    len(tokens) == 4 and directive.isdecimal(),
                    "invalid SPEF *RES entry",
                )
                resistance += spef_value(tokens[-1], scales["*R_UNIT"])
                resistance_count += 1

    require(
        header and named and scales.keys() == SPEF_UNITS.keys(),
        f"invalid SPEF headers {path}",
    )
    require(section is None, "missing SPEF *END")
    require(
        nets > 0
        and ground_count + coupling_count > 0
        and resistance_count > 0
        and ground + coupling > 0
        and resistance > 0
        and math.isfinite(ground + coupling)
        and math.isfinite(resistance),
        f"invalid SPEF electrical data {path}",
    )
    return {
        "net_count": nets,
        "ground_capacitance_count": ground_count,
        "coupling_capacitance_count": coupling_count,
        "resistance_count": resistance_count,
        "ground_capacitance_ff": round(ground, 6),
        "coupling_capacitance_ff": round(coupling, 6),
        "total_capacitance_ff": round(ground + coupling, 6),
        "total_resistance_ohm": round(resistance, 6),
    }


RCX_TOTALS = ("total_capacitance_ff", "coupling_capacitance_ff", "total_resistance_ohm")
RCX_QUANTITIES = ("ground_capacitance_ff", *RCX_TOTALS)
RCX_COUNTS = (
    "net_count",
    "ground_capacitance_count",
    "coupling_capacitance_count",
    "resistance_count",
)


def check_rcx_values(row, actual, fields):
    for key in fields:
        value = row.get(key)
        require(
            finite(value) and value >= 0 and abs(value - actual[key]) <= 1e-3,
            f"RCX electrical mismatch: {key}",
        )


def check_rcx_electrical(row, actual):
    require(
        all(type(row.get(k)) is int and row[k] == actual[k] for k in RCX_COUNTS),
        "RCX electrical count mismatch",
    )
    check_rcx_values(row, actual, RCX_QUANTITIES)


def check_rcx_corners(rows, measured_by_corner, key):
    require(isinstance(rows, list), "invalid RCX corners")
    remaining = set(measured_by_corner)
    for row in rows:
        require(isinstance(row, dict), "invalid RCX row")
        corner = row.get(key)
        require(segment(corner) and corner in remaining, "RCX corner set mismatch")
        remaining.remove(corner)
        actual = measured_by_corner[corner]
        if key == "rc_corner":
            require(row.get("availability") == "available", f"unavailable RCX corner {corner}")
            check_rcx_values(row, actual, RCX_TOTALS)
        else:
            check_rcx_electrical(row, actual)
    require(not remaining, "RCX corner set mismatch")


def check_rcx_metrics(directory, measured_by_corner, require_complete):
    path = directory / "feature/rcx.step.json"
    if not path.exists() and not path.is_symlink():
        require(not require_complete, "missing RCX step metrics")
        return
    require(contained_file(path, directory), "invalid RCX step")
    data = load(path)
    require(
        isinstance(data, dict) and isinstance(data.get("rcx"), dict) and data["rcx"],
        "invalid RCX step",
    )
    facts = data["rcx"]
    electrical = facts.get("electrical_summary")
    require(
        isinstance(electrical, dict) and "corners" in electrical,
        "invalid RCX electrical summary",
    )
    check_rcx_corners(electrical["corners"], measured_by_corner, "corner")
    worst = {
        f"worst_{key}": max(row[key] for row in measured_by_corner.values()) for key in RCX_TOTALS
    }
    check_rcx_values(electrical, worst, worst)
    metrics = facts.get("signoff_metrics")
    require(
        isinstance(metrics, dict)
        and {"coverage", "rc_corners", "parasitic_envelope"} <= metrics.keys(),
        "invalid RCX metrics",
    )
    check_rcx_corners(metrics["rc_corners"], measured_by_corner, "rc_corner")
    envelope = metrics["parasitic_envelope"]
    require(
        isinstance(envelope, dict) and envelope.get("status") == "pass",
        "failed RCX parasitic envelope",
    )
    check_rcx_values(envelope, worst, worst)
    coverage = metrics["coverage"]
    require(
        isinstance(coverage, dict) and coverage.get("status") == "pass",
        "failed RCX coverage",
    )
    # ECC stores both counts in coverage. Reconcile the underlying measurements too.
    for field, key, source, counter in (
        ("missing_count", "missing", facts, "missing_corner_count"),
        ("unparseable_count", "parse_failures", electrical, "parse_failure_count"),
    ):
        counters = (
            (coverage, field),
            (coverage, key),
            (metrics, key),
            (source, counter),
        )
        values = [obj[k] for obj, k in counters if k in obj]
        require(
            (field in coverage or key in coverage)
            and all(type(n) is int and n == 0 for n in values),
            f"invalid RCX {key}",
        )
    for source, field in (
        (coverage, "missing_corners"),
        (coverage, "unparseable_corners"),
        (electrical, "parse_failures"),
    ):
        if field in source:
            value = source[field]
            require(isinstance(value, list) and not value, f"invalid RCX {field}")
    count = len(measured_by_corner)
    for source, field in (
        (coverage, "expected_count"),
        (coverage, "available_count"),
        (electrical, "parsed_corner_count"),
        (facts, "expected_corner_count"),
        (facts, "spef_file_count"),
    ):
        if source is not coverage and field not in source:
            continue
        value = source.get(field)
        require(type(value) is int and value == count, f"invalid RCX {field}")


def rcx(directory):
    tokens = configured_rcx_corners(step_config(directory, "rcx"))
    output = directory / "output"
    require(output.is_dir() and not output.is_symlink(), "invalid RCX output")
    suffixes = (".spef", ".spef.gz")
    spefs = sorted(p for p in output.iterdir() if p.name.endswith(suffixes))
    stems = {spef_logical_stem(p.name) for p in spefs}
    require(len(stems) == len(spefs), "invalid SPEF duplicate")
    design = "gcd"
    require(stems == {f"{design}_{t}" for t in tokens}, "RCX SPEF set mismatch")
    measured_by_corner = {
        spef_logical_stem(path.name).removeprefix(f"{design}_"): check_spef(path, design)
        for path in spefs
    }
    summary_path = directory / "feature/rcx_summary.json"
    check_rcx_metrics(directory, measured_by_corner, require_complete=not summary_path.exists())
    if summary_path.exists() or summary_path.is_symlink():
        require(contained_file(summary_path, directory), "invalid RCX summary")
        summary = corner_summary(summary_path, "RCX")
        require(summary.get("design") == design, "invalid RCX design")
        entries = {}
        seen = set()
        for row in summary["corners"]:
            require(isinstance(row, dict), "invalid RCX row")
            corner, name, stem = row.get("corner"), row.get("file"), row.get("stem")
            require(
                segment(corner)
                and corner in tokens
                and segment(name)
                and name.endswith((".spef", ".spef.gz"))
                and stem == f"{design}_{corner}" == spef_logical_stem(name)
                and row.get("compressed") is name.endswith(".gz")
                and positive(row.get("size_bytes"))
                and name not in entries
                and stem not in seen,
                "invalid RCX SPEF identity",
            )
            check_rcx_electrical(row, measured_by_corner[corner])
            require(
                abs(
                    row["ground_capacitance_ff"]
                    + row["coupling_capacitance_ff"]
                    - row["total_capacitance_ff"]
                )
                <= 1e-5,
                "invalid RCX electrical values",
            )
            entries[name] = row
            seen.add(stem)
        require({p.name for p in spefs} == entries.keys(), "RCX SPEF set mismatch")
        for path in spefs:
            row = entries[path.name]
            require(
                path.stat().st_size == row["size_bytes"],
                "RCX SPEF size mismatch",
            )
    return {"spefs": [p.name for p in spefs], "summary_verified": summary_path.exists()}


def matches_netlist(path, expected):
    step = expected.parents[1]
    if not contained_file(path, step) or not contained_file(expected, step):
        return False
    resolved = path.resolve(strict=True)
    if resolved == expected.resolve(strict=True):
        return True
    # A proof may record the immutable generation behind a materialized output.
    parts = resolved.relative_to(step.resolve(strict=True)).parts
    return (
        len(parts) == 4
        and parts[0] == ".generations"
        and parts[2:] == ("output", expected.name)
        and sha256(path) == sha256(expected)
    )


LEC_FAILURE = re.compile(
    r"\b(?:failed|without|did not prove|not proven|not equivalent|not identical|"
    r"circuits are different|partially(?:\s+|_)?proved|inconclusive|"
    r"SAT solver finished:\s*UNKNOWN|resource limit reached|before completing max_k|"
    r"incomplete|error|abort(?:ed)?|timeout|counterexample|mismatch)\b|"
    r"(?<!\bno )(?<!\bno binary-defined )\bdifference was found\b",
    re.IGNORECASE,
)


def lec_report_lines(report):
    raw = report.read_text()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        require(not raw.lstrip().startswith("{"), "failed LEC status report: JSON")
    else:
        require(not isinstance(parsed, (dict, list)), "failed LEC status report: JSON")
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    require(not any(LEC_FAILURE.search(line) for line in lines), "failed LEC status report")
    return lines


def kepler_lec(directory, workspace, expected_golden, expected_gate):
    golden_step, gate_step = (
        path.parents[1].resolve(strict=True) for path in (expected_golden, expected_gate)
    )
    require(
        golden_step != gate_step
        and golden_step.parent == gate_step.parent == workspace.resolve(strict=True)
        and not expected_golden.samefile(expected_gate),
        "invalid LEC self-comparison or step directories",
    )
    matches = sorted((directory / "output").glob("*_result.json"))
    require(
        len(matches) == 1 and contained_file(matches[0], directory),
        "expected one LEC result",
    )
    doc = load(matches[0])
    require(
        isinstance(doc, dict) and doc.get("status") == "proven",
        "missing proven equivalence result",
    )
    declared = doc.get("status_report")
    require(isinstance(declared, str) and declared.strip(), "missing LEC status report")
    report = directory / declared
    require(
        not (directory / "report").is_symlink()
        and contained_file(report, directory / "report")
        and not report.samefile(matches[0])
        and report.suffix.lower() != ".json",
        "invalid LEC status report",
    )
    lines = lec_report_lines(report)
    require(
        any(
            re.fullmatch(
                r"(?:kepler-formal LEC completed with proven equivalence\.?|"
                r"No (?:binary-defined )?difference was found\.?)",
                line,
                re.IGNORECASE,
            )
            for line in lines
        ),
        "failed LEC status report",
    )
    equiv_status = doc.get("equiv_status")
    if isinstance(equiv_status, str) and equiv_status.strip():
        equiv = directory / equiv_status
        if equiv.exists() or equiv.is_symlink():
            require(
                contained_file(equiv, directory / "report") and equiv.suffix.lower() != ".json",
                "invalid LEC equiv_status",
            )
            lines = lec_report_lines(equiv)
            require(
                not lines
                or any(
                    re.fullmatch(
                        r"^(?:\[\d{4}-\d{2}-\d{2}[^\]]*\](?:\s+\[[^\]]+\])*\s+)?"
                        r"Circuits are (?:EQUIVALENT|IDENTICAL)\.?$",
                        line,
                        re.IGNORECASE,
                    )
                    for line in lines
                ),
                "failed LEC equiv_status",
            )
    require(doc.get("golden_kind", "netlist") == "netlist", "invalid LEC golden kind")
    result = {"status": "proven", "report": report.name}
    netlists = {}
    for side, expected in (("golden", expected_golden), ("gate", expected_gate)):
        name, digest = doc.get(f"{side}_verilog"), doc.get(f"{side}_sha256")
        size = doc.get(f"{side}_size_bytes")
        require(
            isinstance(name, str)
            and name.strip()
            and isinstance(digest, str)
            and re.fullmatch("[a-fA-F0-9]{64}", digest)
            and positive(size),
            f"invalid LEC {side} identity",
        )
        netlist = workspace / name
        require(
            matches_netlist(netlist, expected)
            and netlist.stat().st_size == size == expected.stat().st_size
            and sha256(netlist) == digest.lower(),
            f"LEC {side} netlist mismatch",
        )
        netlists[side] = netlist
        result[f"{side}_sha256"] = digest.lower()
    require(not netlists["golden"].samefile(netlists["gate"]), "LEC self-comparison")
    return result


def harden_gds_merge(directory):
    gds = artifact(directory, ".gds")
    doc = load(gds.with_suffix(".merge.json"))
    require(
        type(doc["schema_version"]) is int
        and doc["schema_version"] == 1
        and doc["status"] == "complete"
        and positive(doc["merged_count"])
        and type(doc["missing_count"]) is int
        and doc["missing_count"] == 0
        and doc["advisory"] == "",
        "incomplete GDS merge",
    )
    require(doc["gds_sha256"] == sha256(gds), "GDS hash mismatch")
    return {"gds_sha256": doc["gds_sha256"], "merged_count": doc["merged_count"]}


def passed(result, name, details):
    result["details"][name] = details
    result[name] = True


PNR_INPUTS = {
    "routing",
    "filler",
}
CANONICAL_STAGE_ORDER = (
    "synthesis",
    "placement",
    "cts",
    "routing",
    "post_route_lec",
    "rcx",
    "sta",
    "harden",
)


def lec_input_step(steps, info):
    record = steps["post_route_lec"]
    names = list(steps)
    preceding = names[: names.index("post_route_lec")]
    require("synthesis" in preceding, "missing preceding LEC synthesis")

    def physical(name):
        step = steps[name]
        return (
            name in PNR_INPUTS
            and str(step.get("category", "PNR")).upper() == "PNR"
            and step.get("tool") != "kepler_formal"
        )

    if "input_step" in record or "input_step" in info:
        explicit = record.get("input_step", info.get("input_step"))
        require(
            explicit in preceding
            and physical(explicit)
            and info.get("input_step", explicit) == explicit,
            "invalid LEC input step",
        )
        return explicit
    if "filler" in preceding:
        require(physical("filler"), "invalid LEC filler step")
        return "filler"
    for name in reversed(preceding):
        if physical(name) and steps[name]["state"] != "Skipped":
            return name
    raise ValueError("missing upstream LEC gate step")


def verify_stages(project, execute, result):
    workspace = project / "gcd-gate"
    records = load(workspace / "home/flow.json")["steps"]
    steps = {s["name"]: s for s in records}
    require(len(steps) == len(records), "ambiguous flow steps")
    order = [s["name"] for s in records]
    positions = [order.index(name) for name in CANONICAL_STAGE_ORDER if name in steps]
    require(
        len(positions) == len(CANONICAL_STAGE_ORDER) and positions == sorted(positions),
        "out-of-order or incomplete PlaceOpt flow stages",
    )
    if "filler" in steps:
        require(
            order.index("routing") < order.index("filler") < order.index("post_route_lec"),
            "out-of-order filler stage",
        )
    if "emir" in steps:
        require(
            steps["emir"].get("state") in ("Success", "Skipped"),
            f"emir state is {steps['emir'].get('state')}",
        )

    def step(name):
        item = steps[name]
        require(item["state"] == "Success", f"{name} state is {item['state']}")
        raw_dir = item["directory"]
        require(segment(raw_dir), f"invalid {name} directory")
        directory = workspace / raw_dir
        require(
            not directory.is_symlink()
            and directory.is_dir()
            and directory.resolve().is_relative_to(workspace.resolve()),
            f"invalid {name} directory",
        )
        return directory

    synth = step("synthesis")
    passed(result, "synthesis", synthesis(synth, project))
    passed(result, "abc", abc(synth, execute))
    passed(result, "read_slang", read_slang(project, execute))
    for name in ("placement", "cts", "routing"):
        passed(result, name, placeopt_stage(step(name), name, steps[name], project))
    passed(result, "rcx", rcx(step("rcx")))
    passed(result, "sta", sta(step("sta")))
    lec = step("post_route_lec")
    info = steps["post_route_lec"].get("info", {})
    require(isinstance(info, dict), "invalid LEC info")
    golden = step_netlist(synth, "synthesis", project)
    if "golden_verilog" in info:
        explicit = info["golden_verilog"]
        require(
            valid_string(explicit) and matches_netlist(workspace / explicit, golden),
            "declared LEC golden netlist mismatch",
        )
    gate_step_name = lec_input_step(steps, info)
    gate = step_netlist(step(gate_step_name), gate_step_name, project)
    passed(result, "kepler_lec", kepler_lec(lec, workspace, golden, gate))
    passed(result, "harden_gds_merge", harden_gds_merge(step("harden")))


def fail(error):
    raise error


def files(tree):
    require(tree.is_dir() and not tree.is_symlink(), f"invalid component tree {tree}")
    for root, _, names in os.walk(tree, onerror=fail):
        for name in sorted(names):
            path = Path(root, name)
            if not path.is_symlink() and path.is_file():
                yield path


def copy_notices(tree, destination):
    copied = []
    for file in files(tree):
        if (
            re.search(r"licen[sc]e|notice|copying|copyright", file.name, re.IGNORECASE)
            and file.stat().st_size <= 4 << 20
        ):
            target = destination / file.relative_to(tree)
            data = file.read_bytes()
            write_bytes_atomic(target, data)
            if data:
                copied.append(target)
    return copied


def source(component):
    return {
        key: component.get(key, "NOASSERTION")
        for key in (
            "version",
            "commit",
            "archive_sha256",
            "tree_sha256",
            "size",
            "license",
            "mirrors",
        )
    }


def is_elf(path):
    with path.open("rb") as stream:
        return stream.read(4) == b"\x7fELF"


def inspect_elf(tree, path):
    dynamic = subprocess.check_output(
        ["/usr/bin/readelf", "-Wd", path],
        text=True,
        stderr=subprocess.PIPE,
        env={**os.environ, "LC_ALL": "C"},
    )
    in_tree = path.is_relative_to(tree)
    entry = {
        "path": str(path.relative_to(tree) if in_tree else path),
        "in_tree": in_tree,
        "sha256": sha256(path),
    }
    for tag in ("NEEDED", "RPATH", "RUNPATH", "SONAME"):
        entry[tag] = re.findall(rf"\({tag}\)[^\n]*?\[([^\]]*)\]", dynamic)
    return entry


def system_library_dirs(config=Path("/etc/ld.so.conf")):
    seen, directories = set(), []

    def read(path):
        path = path.resolve()
        if path in seen or not path.is_file():
            return
        seen.add(path)
        for line in path.read_text().splitlines():
            fields = line.partition("#")[0].split()
            if not fields:
                continue
            if fields[0] == "include":
                for pattern in fields[1:]:
                    for match in sorted(glob.glob(str(path.parent / pattern))):
                        read(Path(match))
            else:
                directories.append(Path(fields[0]))

    read(config)
    directories.extend(
        Path(d)
        for d in (
            "/lib/x86_64-linux-gnu",
            "/usr/lib/x86_64-linux-gnu",
            "/lib64",
            "/usr/lib64",
            "/lib",
            "/usr/lib",
        )
    )
    return list(dict.fromkeys(directories))


def expand_origin(value, requester):
    return re.sub(r"\$(?:\{ORIGIN\}|ORIGIN\b)", lambda _: str(requester.parent), value)


def wrapper_library_paths(tree):
    """Interpret release path assignments without executing the wrapper."""
    wrapper = tree / "kepler-formal"
    if wrapper.is_symlink() or not wrapper.is_file() or is_elf(wrapper):
        return []
    script = wrapper.read_text()
    require("\0" not in script, "invalid Kepler wrapper")
    variables = {"LD_LIBRARY_PATH": ""}

    def expand(match):
        key = match[1] or match[2]
        require(key in variables, "unknown Kepler wrapper variable")
        return variables[key]

    paths = []
    exported = False
    for line in script.replace("\\\n", "").splitlines():
        line = re.sub(r"\s+#.*$", "", line.strip()).strip()
        if not line or line.startswith("#"):
            continue
        if line == "unset LD_LIBRARY_PATH":
            paths = []
            variables["LD_LIBRARY_PATH"] = ""
            exported = False
            continue
        if line == "export LD_LIBRARY_PATH":
            exported = True
            continue
        assignment = re.fullmatch(r"(export\s+)?(\w+)=(.*?);?", line)
        if not assignment:
            require(
                "LD_LIBRARY_PATH=" not in line,
                "unsupported Kepler wrapper assignment",
            )
            continue
        export, name, value = assignment.groups()
        if name not in {"DIR", "SCRIPT_DIR", "ROOT", "BASE", "LD_LIBRARY_PATH"}:
            continue
        require(
            "'" not in value or "$" not in value,
            "unsupported quoted wrapper variable",
        )
        value = value.replace('"', "").replace("'", "")
        value = re.sub(
            r"\$\(dirname\s+(?:--\s+)?(?:\$0|\$\{0\}|\$\{BASH_SOURCE\[0\]\})\s*\)",
            lambda _: str(tree),
            value,
        )
        cd = re.fullmatch(r"\$\(cd\s+(?:--\s+)?(.+?)\s*&&\s*pwd(?: -P)?\)", value)
        if cd:
            value = cd[1]
        if name == "LD_LIBRARY_PATH":
            exported |= bool(export)
            previous = variables[name]
            value = value.replace(
                "${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}",
                ":" + previous if previous else "",
            )
            value = value.replace("${LD_LIBRARY_PATH:-}", previous)
        value = re.sub(r"\$(?:\{(\w+)\}|(\w+))", expand, value)
        require(
            not re.search(r"[$\x00\x60;|&<>]", value),
            "unsupported Kepler wrapper expression",
        )
        variables[name] = value
        if name == "LD_LIBRARY_PATH":
            paths = []
            for entry in value.split(":"):
                if not entry:
                    continue
                try:
                    path = (tree / entry).resolve(strict=True)
                except (OSError, RuntimeError) as exc:
                    raise ValueError(
                        f"invalid Kepler wrapper directory {entry}",
                    ) from exc
                require(
                    path != tree and path.is_relative_to(tree) and path.is_dir(),
                    f"invalid Kepler wrapper directory {entry}",
                )
                paths.append(path)
    return paths if exported else []


def library_search(requester, item, inherited, wrapper_ld_paths, system):
    def paths(tag):
        entries = (p for group in item[tag] for p in group.split(":"))
        return [Path(expand_origin(p, requester)) for p in entries]

    rpath = [] if item["RUNPATH"] else paths("RPATH")
    chain = tuple(dict.fromkeys([*rpath, *inherited]))
    return [*chain, *wrapper_ld_paths, *paths("RUNPATH"), *system], chain


def resolve_library(requester, needed, directories):
    if "/" in needed:
        candidates = [Path(expand_origin(needed, requester))]
    else:
        candidates = (directory / needed for directory in directories)
    for path in candidates:
        try:
            resolved = path.resolve(strict=True)
            if resolved.is_file() and is_elf(resolved):
                return resolved
        except (OSError, RuntimeError):
            continue
    return None


def kepler_dependencies_audit(tree, component, report):
    require(component["license"] == "Apache-2.0", "unexpected Kepler license")
    require(not tree.is_symlink(), "invalid Kepler tree")
    tree = tree.resolve(strict=True)
    roots = sorted(path for path in files(tree) if is_elf(path))
    require(roots, "no Kepler ELF binaries")
    wrapper_ld_paths = wrapper_library_paths(tree)
    system = system_library_dirs()
    pending = deque((path, ()) for path in roots)
    inspected, dependencies, unresolved = {}, set(), []
    visited, names = set(), set()
    while pending:
        path, inherited = pending.popleft()
        # RUNPATH is local to the requester. Different inherited RPATHs may
        # resolve the same NEEDED entry to different libraries.
        if (path, inherited) in visited:
            continue
        visited.add((path, inherited))
        if path not in inspected:
            inspected[path] = inspect_elf(tree, path)
        item = inspected[path]
        names.update([path.name, *item["SONAME"], *item["NEEDED"]])
        search, chain = library_search(path, item, inherited, wrapper_ld_paths, system)
        for needed in item["NEEDED"]:
            if needed in ("linux-vdso.so.1", "linux-gate.so.1"):
                continue
            target = resolve_library(path, needed, search)
            if target is None:
                unresolved.append({"requester": item["path"], "needed": needed})
                continue
            names.add(target.name)
            if target not in inspected:
                try:
                    inspected[target] = inspect_elf(tree, target)
                except (OSError, subprocess.CalledProcessError):
                    unresolved.append({"requester": item["path"], "needed": needed})
                    continue
            dependencies.add(target)
            pending.append((target, chain))

    inventory = [inspected[path] for path in roots]
    graph = {item["path"]: item["NEEDED"] for item in inspected.values()}
    blocked = re.compile(r"lib(readline|gdbm|gmp|mpfr|klayout|gpl|agpl)", re.IGNORECASE)
    violations = sorted(name for name in names if blocked.search(name))
    audit = dict(
        source(component),
        upstream="https://github.com/openecos-projects/kepler-formal",
        elf=inventory,
        wrapper_ld_library_path=[str(p.relative_to(tree)) for p in wrapper_ld_paths],
        transitive_dependencies=[inspected[path] for path in sorted(dependencies)],
        dt_needed=graph,
        unresolved=unresolved,
        disallowed=violations,
    )
    licenses = report / "licenses"
    write(licenses / "kepler-formal-dependencies-audit.json", audit)
    write(report / "sources/kepler-formal-source.json", audit)
    notices = copy_notices(tree, licenses / "kepler-formal")
    apache = Path("/usr/share/common-licenses/Apache-2.0")
    license_file = licenses / "kepler-formal-LICENSE.txt"
    if apache.is_file():
        shutil.copyfile(apache, license_file)
    elif notices:
        preferred = min(notices, key=lambda p: ("license" not in p.name.lower(), p))
        shutil.copyfile(preferred, license_file)
    else:
        license_file.write_text(
            "Kepler Formal is licensed under the Apache License, Version 2.0 (Apache-2.0).\n"
            "https://www.apache.org/licenses/LICENSE-2.0\n"
            f"Upstream source at {audit['upstream']}\n"
        )
    require(
        not unresolved,
        f"unresolved Kepler dependencies: {unresolved}, disallowed: {violations}",
    )
    require(not violations, f"disallowed Kepler dependencies: {violations}")
    return {"elf_count": len(inventory), "license": component["license"]}


VERSION_NAMES = {"__version__", "version"}
KLAYOUT_SUBMODULES = {"tl", "tlcore", "_version", "db", "lay", "rdb", "lib", "pya", "pex"}


def _is_string_literal(node):
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _is_pure_literal(node):
    return isinstance(node, ast.Constant) or (
        isinstance(node, (ast.Tuple, ast.List))
        and all(_is_pure_literal(item) for item in node.elts)
    )


def _is_dunder(name):
    return len(name) >= 4 and name.startswith("__") and name.endswith("__")


def _is_klayout_metadata_import(node):
    if any(alias.name == "*" for alias in node.names):
        return False
    if node.level == 0 and node.module == "__future__":
        return all(alias.name == "annotations" and alias.asname is None for alias in node.names)

    module = node.module
    if (node.level, module) in {(1, None), (0, "klayout")}:
        if any(alias.name not in KLAYOUT_SUBMODULES for alias in node.names):
            return False
    elif node.level == 1:
        if module.split(".")[0] not in KLAYOUT_SUBMODULES:
            return False
    elif node.level == 0 and module.startswith("klayout."):
        if module.split(".")[1] not in KLAYOUT_SUBMODULES:
            return False
    else:
        return False

    is_version_source = (node.level, module) in {
        (1, "tl"),
        (1, "_version"),
        (0, "klayout.tl"),
        (0, "klayout._version"),
    }
    for alias in node.names:
        local_name = alias.asname or alias.name
        if _is_dunder(local_name) and local_name != "__version__":
            return False
        if local_name in VERSION_NAMES and not (is_version_source and alias.name in VERSION_NAMES):
            return False
    return True


def klayout_metadata_version(value):
    require(
        re.fullmatch(r"\d+\.\d+(?:\.\d+)*", value),
        f"unsupported KLayout metadata version: {value}",
    )
    return value


def klayout_metadata_versions(path):
    raw = path.read_bytes()
    invalid_encoding = f"invalid KLayout metadata encoding in {path.name}"
    require(b"\x00" not in raw, invalid_encoding)
    if path.name == "METADATA":
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(invalid_encoding) from exc
        message = email.parser.Parser(policy=email.policy.default).parsestr(text)
        for header in message.get_all("version", []):
            value = str(header).strip()
            require(
                "\n" not in header and "\r" not in header,
                f"unsupported KLayout metadata version: {value}",
            )
            yield klayout_metadata_version(value)
        return
    # Honor Python's encoding cookie without allowing codecs that can rewrite source.
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
    except (SyntaxError, LookupError, UnicodeDecodeError) as exc:
        raise ValueError(f"unsupported KLayout metadata encoding in {path.name}") from exc
    norm = encoding.lower().replace("_", "-")
    require(
        norm in {"utf-8", "utf-8-sig", "ascii"},
        f"unsupported KLayout metadata encoding in {path.name}: {encoding}",
    )
    try:
        raw.decode("utf-8-sig" if norm == "utf-8-sig" else "utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(invalid_encoding) from exc
    try:
        tree = ast.parse(raw)
    except (SyntaxError, ValueError) as exc:
        raise ValueError(f"invalid KLayout metadata syntax in {path.name}") from exc
    versions = set()
    # Only accept declarative metadata. Executable statements can change the
    # module namespace without ever mentioning a version name as a target.
    for node in tree.body:
        error = f"unsupported KLayout metadata statement in {path.name}:{node.lineno}"
        if isinstance(node, ast.Pass):
            continue
        if isinstance(node, ast.Expr) and _is_string_literal(node.value):
            continue
        if isinstance(node, ast.ImportFrom):
            require(_is_klayout_metadata_import(node), error)
            continue
        if isinstance(node, ast.Assign):
            require(all(isinstance(t, ast.Name) for t in node.targets), error)
            targets = node.targets
        else:
            require(isinstance(node, ast.AnnAssign), error)
            require(isinstance(node.target, ast.Name) and bool(node.simple), error)
            require(
                isinstance(node.annotation, ast.Name) or _is_string_literal(node.annotation), error
            )
            targets = [node.target]

        require(
            all(not _is_dunder(t.id) or t.id in {"__version__", "__all__"} for t in targets),
            error,
        )
        if any(t.id in VERSION_NAMES for t in targets):
            require(_is_string_literal(node.value), error)
            versions.add(klayout_metadata_version(node.value.value))
        else:
            require(node.value is None or _is_pure_literal(node.value), error)
    yield from versions


def klayout_version(metadata, inventory):
    meta_versions = set()
    for path in metadata:
        meta_versions.update(klayout_metadata_versions(path))
    require(len(meta_versions) <= 1, "conflicting KLayout metadata versions")
    lib_versions = set()
    for item in inventory:
        for name in [*item["SONAME"], Path(item["path"]).name]:
            match = re.search(r"\.so\.(.+)$", name)
            if match:
                suffix = match.group(1)
                require(
                    re.fullmatch(r"\d+(?:\.\d+)*", suffix),
                    f"unsupported KLayout library version: {suffix}",
                )
                lib_versions.add(suffix)
    version = (
        next(iter(meta_versions))
        if meta_versions
        else max(lib_versions, key=lambda v: v.count("."), default="")
    )
    if "." not in version:
        return None
    for lib_ver in lib_versions:
        if lib_ver == version or (lib_ver.count(".") <= 1 and version.startswith(lib_ver + ".")):
            continue
        raise ValueError(f"conflicting bundled KLayout versions: {version} vs {lib_ver}")
    return version


# Audited PyPI sdist from ECC's uv.lock, for bundles that omit the lockfile.
KLAYOUT_SOURCE_LOCK = {
    "0.30.2": {
        "url": "https://files.pythonhosted.org/packages/0c/31/e3a3b3413d81fbc31e7176182410d0fb8bda73ae4f380ca4030661e62ea7/klayout-0.30.2.tar.gz",
        "sha256": "1d1b919f02b24d579c8c063407352e39a86b74c3149572d4880a0fae83634ba5",
        "size": 3846876,
    }
}


def source_identity(binding, url, checksum, size=None):
    require(
        isinstance(url, str) and url and "#" not in url,
        "invalid source archive URL",
    )
    require(
        isinstance(checksum, str) and SHA.fullmatch(checksum),
        "invalid source archive SHA-256",
    )
    require(size is None or positive(size), "invalid source archive size")
    return binding, url, checksum, size


def declared_source(component, prefixes, policy, override_url, override_sha):
    declared = None
    for prefix in prefixes:
        if any(prefix + field in component for field in ("url", "sha256", "size")):
            entry = source_identity(
                "snapshot",
                component.get(prefix + "url"),
                component.get(prefix + "sha256"),
                component.get(prefix + "size"),
            )
            if declared is None:
                declared = entry
    if override_url is not None or override_sha is not None:
        require(policy and policy.loopback, "source overrides require --allow-insecure-upstream")
        override = source_identity("test_override", override_url, override_sha)
        # Test overrides cannot replace an authenticated snapshot binding.
        return declared or override
    return declared


def klayout_identity(
    tree,
    component,
    version,
    policy,
    override_url=None,
    override_sha=None,
):
    declared = declared_source(
        component,
        ("klayout_source_archive_", "source_archive_"),
        policy,
        override_url,
        override_sha,
    )
    if declared:
        return declared

    lock = tree / "uv.lock"
    if lock.exists() or lock.is_symlink():
        require(contained_file(lock, tree), "invalid ECC uv.lock")
        with lock.open("rb") as stream:
            packages = tomllib.load(stream).get("package", [])
        matches = []
        for package in packages:
            if (package.get("name"), package.get("version")) == ("klayout", version):
                matches.append(package)
        if matches:
            require(len(matches) == 1, "ambiguous KLayout source in uv.lock")
            sdist = matches[0].get("sdist")
            require(isinstance(sdist, dict), "missing KLayout sdist in uv.lock")
            checksum = sdist.get("hash")
            require(
                isinstance(checksum, str) and checksum.startswith("sha256:"),
                "invalid uv.lock SHA-256",
            )
            return source_identity(
                "ecc_tree_lock",
                sdist.get("url"),
                checksum[7:],
                sdist.get("size"),
            )
    pin = KLAYOUT_SOURCE_LOCK.get(version)
    require(pin, f"no authenticated KLayout source SHA-256 for {version}")
    return source_identity("gate_lock", pin["url"], pin["sha256"], pin["size"])


def source_members(archive, project, *, allow_hardlinks=False):
    def safe(name):
        return (
            bool(name)
            and not Path(name).is_absolute()
            and ".." not in Path(name).parts
            and "\\" not in name
        )

    for member in archive:
        require(safe(member.name), f"unsafe {project} member path")
        if member.issym() or (allow_hardlinks and member.islnk()):
            require(safe(member.linkname), f"unsafe {project} link")
            continue
        require(member.isdir() or member.isfile(), f"unsafe {project} member type")
        if member.isfile() and member.size:
            yield member


def check_klayout_tar(path, version):
    metadata = sources = False
    license_text = None
    try:
        with tarfile.open(path, "r:*") as archive:
            for member in source_members(archive, "KLayout", allow_hardlinks=True):
                name = Path(member.name)
                if name.name in (
                    "PKG-INFO",
                    "pyproject.toml",
                    "setup.py",
                    "CMakeLists.txt",
                ):
                    with archive.extractfile(member) as stream:
                        text = stream.read(1 << 20).decode("utf-8", "replace")
                    if name.name == "PKG-INFO":
                        if re.search(r"(?im)^Name:\s*klayout\s*$", text) and re.search(
                            rf"(?m)^Version:\s*{re.escape(version)}\s*$", text
                        ):
                            metadata = True
                    elif "klayout" in text.lower() and re.search(
                        rf"(?<![\w.]){re.escape(version)}(?![\w.])", text
                    ):
                        metadata = True
                elif name.name.upper().startswith(("LICENSE", "COPYING")):
                    if license_text is None and member.size <= 4 << 20:
                        with archive.extractfile(member) as stream:
                            license_text = stream.read()
                elif name.suffix.lower() in {
                    ".c",
                    ".cc",
                    ".cpp",
                    ".cxx",
                    ".h",
                    ".hpp",
                    ".py",
                    ".rb",
                }:
                    sources = True
    except (tarfile.TarError, EOFError) as error:
        raise ValueError("invalid KLayout tar archive") from error
    require(
        metadata and sources and license_text and license_text.strip(),
        "incomplete KLayout source archive",
    )
    return license_text


MAX_RETAINED_SOURCE_BYTES = 256 << 20


def retain_source_archive(identity, project, tag, policy, opener, report, check_tar):
    binding, url, expected, expected_size = identity
    request = policy.request(
        url, {"User-Agent": "ecos-installer/1.0", "Accept-Encoding": "identity"}
    )
    digest = hashlib.sha256()
    size = 0
    for name in ("sources", "licenses"):
        folder = report / name
        require(not folder.is_symlink(), f"unsafe {project} evidence directory")
        folder.mkdir(parents=True, exist_ok=True)
    relative = f"sources/{project.lower()}-{tag}.tar.gz"
    retained = report / relative
    require(not retained.is_symlink(), f"unsafe {project} archive path")
    with tempfile.TemporaryDirectory(dir=retained.parent) as tmp:
        path = Path(tmp) / "source.tar.gz"
        with opener(request, timeout=120) as response, path.open("wb") as output:
            encoding = response.headers.get("Content-Encoding", "identity")
            require(
                response.status == 200
                and response.headers.get_content_type()
                not in ("text/html", "application/xhtml+xml")
                and encoding.lower() == "identity",
                f"invalid {project} archive response",
            )
            while block := response.read(1024 * 1024):
                size += len(block)
                require(
                    size <= MAX_RETAINED_SOURCE_BYTES,
                    f"{project} source exceeds retention limit",
                )
                require(
                    expected_size is None or size <= expected_size,
                    f"{project} source size mismatch",
                )
                digest.update(block)
                output.write(block)
            length = response.headers.get("Content-Length")
            require(
                size and (length is None or length == str(size)),
                f"empty or truncated {project} archive",
            )
        require(
            expected_size is None or expected_size == size,
            f"{project} source size mismatch",
        )
        require(
            digest.hexdigest() == expected,
            f"{project} source archive SHA-256 mismatch",
        )
        if urlsplit(url).path.lower().endswith((".gz", ".tgz")):
            with path.open("rb") as stream:
                require(
                    stream.read(2) == b"\x1f\x8b",
                    f"expected gzip {project} source archive",
                )
        license_text = check_tar(path)
        license_file = report / f"licenses/{project.lower()}-SOURCE-LICENSE.txt"
        write_bytes_atomic(license_file, license_text)
        path.replace(retained)
        require(
            not retained.is_symlink()
            and retained.is_file()
            and retained.stat().st_size == size
            and sha256(retained) == expected,
            f"invalid retained {project} source archive",
        )
        return {
            "source_archive_url": url,
            "source_archive_sha256": expected,
            "source_archive_size": size,
            "source_binding": binding,
            "source_verified": True,
            "retained_archive": relative,
        }


def klayout_archive(identity, version, policy, opener, report):
    return retain_source_archive(
        identity,
        "KLayout",
        version,
        policy,
        opener,
        report,
        lambda path: check_klayout_tar(path, version),
    )


def klayout_gpl_audit(
    tree,
    ecc_component,
    merged,
    report,
    policy,
    opener,
    source_url_override=None,
    source_sha_override=None,
):
    require(merged is True, "KLayout requires a verified GDS merge")
    inventory, metadata = [], []
    for path in files(tree):
        package = "klayout" in path.relative_to(tree).parts
        dist_info = path.name == "METADATA" and path.parent.match("klayout*.dist-info")
        module = path.name in ("_version.py", "__init__.py")
        if dist_info or (module and path.parent.name == "klayout"):
            metadata.append(path)
        if (
            (package or path.name.startswith(("libklayout", "klayout.")))
            and re.search(r"\.so(?:\.|$)", path.name)
            and is_elf(path)
        ):
            inventory.append(inspect_elf(tree, path))
    require(inventory, "no bundled KLayout shared libraries")
    version = klayout_version(metadata, inventory)
    require(version, "unable to identify bundled KLayout version")
    identity = klayout_identity(
        tree, ecc_component, version, policy, source_url_override, source_sha_override
    )
    archive = klayout_archive(identity, version, policy, opener, report)
    archive["ecc_source"] = source(ecc_component)
    upstream = "https://github.com/KLayout/klayout"
    audit = {
        "version": version,
        "upstream": upstream,
        **archive,
        "pypi": "klayout",
        "shared_libraries": inventory,
        "license": "GPL-3.0-or-later",
        "harden_gds_merge": merged,
        "integration": "in-process",
    }
    write(report / "sources/klayout-source.json", audit)
    write(report / "licenses/klayout-gpl-audit.json", audit)
    gpl = Path("/usr/share/common-licenses/GPL-3")
    if gpl.is_file():
        shutil.copyfile(gpl, report / "licenses/GPL-3.0.txt")
    (report / "licenses/klayout-GPL-3.0-or-later-notice.txt").write_text(
        f"KLayout {version} is bundled in ECC for in-process GDS merging.\n"
        f"Source archive: {archive['source_archive_url']}\nSHA-256: {archive['source_archive_sha256']}\n"
        "Automated review verified the bundled shared libraries and completed GDS merge.\n"
        "See klayout-gpl-audit.json for hashes and dependencies. Release owners must review\n"
        "the combined distribution and provide corresponding source including any changes.\n"
        "GPL-3.0-or-later permits use, modification and redistribution under its terms,\n"
        "without warranty. Preserve notices and provide the license and corresponding source.\n"
        "https://www.gnu.org/licenses/gpl-3.0.html\n"
        f"Upstream source at {upstream} and https://pypi.org/project/klayout/ (match version above).\n"
    )
    return {"version": version, "shared_libraries": len(inventory), **archive}


def gpl_v3(data):
    try:
        text = data.decode("utf-8").lower()
    except UnicodeDecodeError:
        return False
    return (
        "gnu general public license" in text
        and "version 3" in text
        and ("free software foundation" in text or "terms and conditions" in text)
    )


def check_opensta_tar(path):
    metadata = sources = False
    license_text = None
    try:
        with tarfile.open(path, "r:*") as archive:
            for member in source_members(archive, "OpenSTA"):
                name = Path(member.name)
                if name.name == "CMakeLists.txt" and member.size <= 1 << 20:
                    with archive.extractfile(member) as stream:
                        text = stream.read(1 << 20).decode("utf-8", "replace")
                    if "opensta" in text.lower():
                        metadata = True
                elif name.name.upper() in ("LICENSE", "COPYING") and member.size <= 4 << 20:
                    with archive.extractfile(member) as stream:
                        data = stream.read()
                    if gpl_v3(data):
                        license_text = data
                elif name.suffix.lower() in {
                    ".c",
                    ".cc",
                    ".cpp",
                    ".cxx",
                    ".h",
                    ".hh",
                    ".hpp",
                    ".tcl",
                }:
                    sources = True
    except (tarfile.TarError, EOFError) as error:
        raise ValueError("invalid OpenSTA tar archive") from error
    require(metadata and sources and license_text, "incomplete OpenSTA source archive")
    return license_text


def placeopt_manifest(tree, version_line, component=None):
    path = tree / "share/ecc-placeopt/build-manifest.json"
    require(contained_file(path, tree), "missing or unsafe PlaceOpt build manifest")
    manifest = load(path)
    require(
        isinstance(manifest, dict)
        and type(manifest.get("schema_version")) is int
        and manifest["schema_version"] == 1
        and manifest.get("opensta_linked") is True
        and isinstance(manifest.get("timing_backend_capabilities"), list)
        and "opensta" in manifest["timing_backend_capabilities"]
        and valid_string(manifest.get("profile"))
        and manifest["profile"].endswith("-opensta")
        and valid_string(manifest.get("version")),
        "invalid PlaceOpt OpenSTA build manifest",
    )
    if version_line is not None:
        require(
            valid_string(version_line)
            and version_line.startswith("ecc-placeopt ")
            and len(version_line.split()) >= 2
            and version_line.split()[1] == manifest["version"],
            "ecc-placeopt version mismatch",
        )
    if "placeopt_commit" in manifest:
        placeopt_commit = manifest["placeopt_commit"]
    else:
        placeopt_commit = manifest.get("git_commit")
    ecc_tools_commit = manifest.get("ecc_tools_commit")
    require(
        valid_string(placeopt_commit)
        and GIT_COMMIT.fullmatch(placeopt_commit)
        and valid_string(ecc_tools_commit)
        and GIT_COMMIT.fullmatch(ecc_tools_commit),
        "invalid PlaceOpt build provenance commits",
    )
    if "opensta_commit" in manifest:
        require(
            valid_string(manifest["opensta_commit"])
            and GIT_COMMIT.fullmatch(manifest["opensta_commit"]),
            "invalid PlaceOpt OpenSTA commit",
        )
    if component is not None:
        comp_version = component.get("version")
        comp_commit = component.get("commit")
        require(valid_string(comp_version), "ecc-placeopt snapshot version mismatch")
        if comp_commit is not None:
            require(
                valid_string(comp_commit)
                and GIT_COMMIT.fullmatch(comp_commit)
                and comp_commit.lower() == placeopt_commit.lower(),
                "ecc-placeopt snapshot commit mismatch",
            )
        if "-nightly." not in comp_version:
            require(
                comp_version == manifest["version"]
                or comp_version.startswith(manifest["version"] + "-"),
                "ecc-placeopt snapshot version mismatch",
            )
    for rel_key in ("elf_relpath", "entrypoint_relpath"):
        rel_val = manifest.get(rel_key)
        if rel_key == "entrypoint_relpath" and rel_val is None:
            continue
        require(
            valid_string(rel_val)
            and not Path(rel_val).is_absolute()
            and ".." not in Path(rel_val).parts
            and "\\" not in rel_val,
            "invalid PlaceOpt ELF identity",
        )
    require(
        isinstance(manifest.get("elf_sha256"), str) and SHA.fullmatch(manifest["elf_sha256"]),
        "invalid PlaceOpt ELF identity",
    )
    return manifest


def placeopt_elf_inventory(tree, manifest):
    binary = tree / manifest["elf_relpath"]
    require(contained_file(binary, tree) and is_elf(binary), "invalid PlaceOpt ELF")
    entry_rel = manifest.get("entrypoint_relpath", "bin/ecc-placeopt")
    entry = tree / entry_rel
    require(
        contained_file(entry, tree) and os.access(entry, os.X_OK), "invalid PlaceOpt entrypoint"
    )
    inventory = {}
    for path in sorted(files(tree)):
        if not is_elf(path):
            continue
        item = inspect_elf(tree, path)
        inventory[path] = item
        for entry_path in item["RPATH"] + item["RUNPATH"]:
            require("/nix/store/" not in entry_path, f"PlaceOpt Nix store path in {path}")
        for needed in item["NEEDED"]:
            require(
                not re.search(r"libpython|libtorch_python|pybind11", needed, re.IGNORECASE),
                f"disallowed PlaceOpt dependency {needed} in {path}",
            )
    require(
        binary in inventory and inventory[binary]["sha256"] == manifest["elf_sha256"],
        "PlaceOpt ELF SHA-256 mismatch",
    )
    return list(inventory.values())


def opensta_license(tree):
    folder = tree / "share/ecc-placeopt/licenses"
    license_path = folder / "LICENSE.opensta"
    require(
        contained_file(license_path, tree)
        and license_path.stat().st_size <= 4 << 20
        and gpl_v3(license_path.read_bytes()),
        "missing or invalid OpenSTA GPLv3 license",
    )
    for path in (folder / "NOTICE.opensta", folder / "NOTICE"):
        if contained_file(path, tree) and path.stat().st_size <= 4 << 20:
            try:
                text = path.read_text(encoding="utf-8").lower()
            except UnicodeDecodeError:
                continue
            if "opensta" in text and "gpl" in text:
                return license_path
    raise ValueError("missing or invalid OpenSTA notice")


OPENSTA_DEFAULT_UPSTREAM = "https://github.com/zhaoxueyan1/OpenSTA"


def placeopt_opensta_gpl_audit(
    tree,
    component,
    placeopt_verified,
    report,
    policy=None,
    opener=None,
    source_url_override=None,
    source_sha_override=None,
    version_line=None,
):
    require(placeopt_verified is True, "PlaceOpt requires verified placement, CTS and routing")
    require(not tree.is_symlink(), "invalid PlaceOpt tree")
    tree = tree.resolve(strict=True)
    require(
        valid_string(component.get("license"))
        and re.search(
            r"(?<![A-Za-z0-9.-])GPL-3\.0-or-later(?![A-Za-z0-9.-])", component["license"]
        ),
        "expected GPL-3.0-or-later license for OpenSTA-linked ecc-placeopt",
    )
    manifest = placeopt_manifest(tree, version_line, component)
    inventory = placeopt_elf_inventory(tree, manifest)
    license_path = opensta_license(tree)
    report.mkdir(parents=True, exist_ok=True)
    safe_report(report)
    opensta_upstream = (
        component.get("opensta_upstream")
        or manifest.get("opensta_upstream")
        or OPENSTA_DEFAULT_UPSTREAM
    )
    require(valid_string(opensta_upstream), "invalid OpenSTA upstream URL")
    audit = {
        "version": manifest["version"],
        "profile": manifest["profile"],
        "opensta_linked": True,
        "timing_backend_capabilities": manifest["timing_backend_capabilities"],
        "license": "GPL-3.0-or-later",
        "component_license": component["license"],
        "placeopt_source": source(component),
        "elf_relpath": manifest["elf_relpath"],
        "elf_sha256": manifest["elf_sha256"],
        "elf": inventory,
        "placeopt_upstream": "https://github.com/openecos-projects/ecc-placeopt",
        "ecc_tools_upstream": "https://github.com/openecos-projects/ecc-tools",
        "opensta_upstream": opensta_upstream,
        "source_binding": "ecc_tools_submodule",
        "source_verified": False,
    }
    notice = (
        f"ECC PlaceOpt {audit['version']} ({audit['profile']}) links OpenSTA (GPL-3.0-or-later).\n"
        "Preserve the license and notices and provide corresponding source including changes.\n"
        "Upstream repositories and build revisions\n"
    )
    for name in ("placeopt", "ecc_tools", "opensta"):
        key = name + "_commit"
        commit = manifest.get(key)
        if name == "placeopt" and not valid_string(commit):
            commit = manifest.get("git_commit")
        audit[key] = commit if valid_string(commit) else "NOASSERTION"
        notice += f"{audit[name + '_upstream']} @ {audit[key]}\n"

    identity = declared_source(
        component, ("opensta_source_archive_",), policy, source_url_override, source_sha_override
    )
    if identity:
        require(policy and opener, "missing OpenSTA archive transport")
        tag = audit["opensta_commit"]
        if not GIT_COMMIT.fullmatch(tag):
            tag = identity[2]
        audit.update(
            retain_source_archive(
                identity, "OpenSTA", tag, policy, opener, report, check_opensta_tar
            )
        )
        notice += f"Source archive {audit['source_archive_url']}\nSHA-256 {audit['source_archive_sha256']}\n"
    else:
        notice += "OpenSTA comes from the ecc-tools submodule. No source archive was verified.\n"

    licenses = report / "licenses"
    require(not licenses.is_symlink(), "unsafe OpenSTA license directory")
    licenses.mkdir(parents=True, exist_ok=True)
    copy_notices(tree, licenses / "ecc-placeopt")
    write_bytes_atomic(licenses / "ecc-placeopt-opensta-LICENSE.txt", license_path.read_bytes())
    gpl = Path("/usr/share/common-licenses/GPL-3")
    if gpl.is_file():
        write_bytes_atomic(licenses / "GPL-3.0.txt", gpl.read_bytes())
    write_bytes_atomic(
        licenses / "placeopt-opensta-GPL-3.0-or-later-notice.txt",
        notice.encode("utf-8"),
    )
    write(licenses / "placeopt-opensta-gpl-audit.json", audit)
    write(report / "sources/placeopt-opensta-source.json", audit)
    return audit


def sbom(snap, digest, klayout, placeopt, report):
    root = "SPDXRef-Snapshot"
    packages, relationships = [], []

    def package(
        identifier,
        name,
        version,
        license_id,
        url="NOASSERTION",
        checksum=None,
    ):
        item = {
            "SPDXID": identifier,
            "name": name,
            "versionInfo": version,
            "downloadLocation": url,
            "filesAnalyzed": False,
            "licenseConcluded": "NOASSERTION",
            "licenseDeclared": license_id,
            "copyrightText": "NOASSERTION",
        }
        if checksum:
            item["checksums"] = [{"algorithm": "SHA256", "checksumValue": checksum}]
        packages.append(item)
        return item

    def relate(parent, relationship, child):
        relationships.append(
            {
                "spdxElementId": parent,
                "relationshipType": relationship,
                "relatedSpdxElement": child,
            }
        )

    package(root, "ecos-snapshot", snap["release_tag"], "NOASSERTION", checksum=digest)
    relate("SPDXRef-DOCUMENT", "DESCRIBES", root)
    sources = {}
    for number, (cid, component) in enumerate(sorted(snap["components"].items())):
        sources[cid] = source(component)
        identifier = f"SPDXRef-Component-{number}"
        mirrors = component.get("mirrors")
        package(
            identifier,
            cid,
            component["version"],
            component["license"],
            mirrors[0]["url"] if mirrors else "NOASSERTION",
            component["archive_sha256"],
        )
        relate(root, "CONTAINS", identifier)
        if cid == "ecc":
            relate(identifier, "CONTAINS", "SPDXRef-KLayout")
        if cid == "ecc-placeopt":
            relate(identifier, "CONTAINS", "SPDXRef-OpenSTA")
    klayout_package = package(
        "SPDXRef-KLayout",
        "klayout",
        klayout["version"],
        "GPL-3.0-or-later",
        klayout["source_archive_url"],
        klayout["source_archive_sha256"],
    )
    if retained := klayout.get("retained_archive"):
        klayout_package["sourceInfo"] = f"Verified source at {retained}"
    commit = placeopt.get("opensta_commit")
    tools_commit = placeopt.get("ecc_tools_commit")
    if valid_string(commit) and GIT_COMMIT.fullmatch(commit):
        opensta_version = commit
    elif valid_string(tools_commit) and GIT_COMMIT.fullmatch(tools_commit):
        opensta_version = f"ecc-tools@{tools_commit[:12]}"
    else:
        opensta_version = "NOASSERTION"
    opensta_package = package(
        "SPDXRef-OpenSTA",
        "opensta",
        opensta_version,
        "GPL-3.0-or-later",
        placeopt.get("source_archive_url", placeopt["opensta_upstream"]),
        placeopt.get("source_archive_sha256"),
    )
    if retained := placeopt.get("retained_archive"):
        opensta_package["sourceInfo"] = f"Verified source at {retained}"
    write(
        report / "sources/snapshot-sources.json",
        {"snapshot_digest": digest, "components": sources},
    )
    write(
        report / "sbom.spdx.json",
        {
            "spdxVersion": "SPDX-2.3",
            "dataLicense": "CC0-1.0",
            "SPDXID": "SPDXRef-DOCUMENT",
            "name": "ecos-" + snap["release_tag"],
            "documentNamespace": f"https://release.openecos.com/spdx/{digest}",
            "creationInfo": {
                "created": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "creators": ["Tool: ecos-gcd-gate"],
            },
            "packages": packages,
            "relationships": relationships,
        },
    )


def compliance(snap, data, report, result, args, placeopt_version_line):
    components = snap["components"]
    trees = {}
    for cid, component in components.items():
        tree_hash = component["tree_sha256"]
        require(
            re.fullmatch(r"[\w][\w.:+-]*", cid) and SHA.fullmatch(tree_hash),
            f"invalid component tree identity {cid}",
        )
        tree = data / "ecos/trees" / tree_hash
        if tree.exists():
            copy_notices(tree, report / "licenses/components" / cid)
            trees[cid] = tree
    require("ecc-placeopt" in trees, "missing ecc-placeopt tree")
    passed(
        result,
        "kepler_dependencies_audit",
        kepler_dependencies_audit(
            trees["kepler-formal"],
            components["kepler-formal"],
            report,
        ),
    )
    hosts = {"github.com", "codeload.github.com", "files.pythonhosted.org"}
    ecc = components["ecc"]
    declared_url = ecc.get(
        "klayout_source_archive_url",
        ecc.get("source_archive_url", args.klayout_source_url),
    )
    if isinstance(declared_url, str) and (host := urlsplit(declared_url).hostname):
        hosts.add(host)
    policy = StaticRedirects(args.allow_insecure_upstream, hosts)
    klayout = klayout_gpl_audit(
        trees["ecc"],
        components["ecc"],
        result["harden_gds_merge"],
        report,
        policy,
        static_opener(policy),
        args.klayout_source_url,
        args.klayout_source_sha256,
    )
    passed(result, "klayout_gpl_audit", klayout)
    component = components["ecc-placeopt"]
    hosts = {"github.com", "codeload.github.com"}
    for url in (component.get("opensta_source_archive_url"), args.opensta_source_url):
        if valid_string(url) and (host := urlsplit(url).hostname):
            hosts.add(host)
    policy = StaticRedirects(args.allow_insecure_upstream, hosts)
    placeopt = placeopt_opensta_gpl_audit(
        trees["ecc-placeopt"],
        component,
        all(result[name] is True for name in ("placement", "cts", "routing")),
        report,
        policy,
        static_opener(policy),
        args.opensta_source_url,
        args.opensta_source_sha256,
        version_line=placeopt_version_line,
    )
    passed(result, "placeopt_opensta_gpl_audit", placeopt)
    sbom(snap, result["snapshot_digest"], klayout, placeopt, report)


def safe_report(report):
    require(not report.is_symlink(), "unsafe report directory")
    for root, dirs, names in os.walk(report, onerror=fail):
        for entry in dirs + names:
            path = Path(root, entry)
            require(
                not path.is_symlink() and (path.is_file() or path.is_dir()),
                f"unsafe report entry {path}",
            )


def accept(args, result):
    env = environment()
    args.work_dir.mkdir(parents=True, exist_ok=True)
    snap = candidate_snapshot(args)
    client = Ecosup(args, env)
    has_agent = "ecos-agent" in snap["components"]
    if has_agent:
        require("studio_agent" in snap.get("suites", {}), "missing studio_agent suite")
    with CandidateMirrorServer(
        args.candidate_dir,
        snap,
        args.allow_insecure_upstream,
    ) as server:

        def install(profile, option):
            client.run(
                "install",
                "--channel",
                args.channel,
                "--version",
                args.release_tag,
                "--profile",
                profile,
                option,
                "--pdk-profile",
                "standard",
                "--expected-snapshot",
                args.snapshot_digest,
                mirror=server.url,
            )

        install("cli", "--with-toolchain")
        if has_agent:
            install("studio", "--with-agent")
    client.run("doctor", "--verify-integrity")
    execute = client.execute
    version = decode(execute("ecc", "version", "--json", capture=True))
    verification = decode(
        execute("ecc", "pdk", "verify", "--profile", "standard", "--json", capture=True)
    )
    data = Path(env["XDG_DATA_HOME"])
    probe = measure_agent(execute) if has_agent else None
    result["compatibility"] = build_compatibility(snap, version, verification, probe)
    require(
        result["compatibility"] == snap["compatibility"],
        "candidate compatibility mismatch",
    )

    placeopt_version_line = (
        execute("ecc-placeopt", "--version", capture=True).decode("utf-8").strip()
    )
    require(placeopt_version_line.startswith("ecc-placeopt "), "invalid ecc-placeopt version")
    project = args.work_dir / "gcd-project"
    require(not project.exists(), "GCD project must be fresh")
    execute("ecc", "init", project, "--example", "gcd")
    # ICS55 v2 does not supply the technology file for advisory EMIR.
    execute("ecc", "flow", "edit", "--disable", "emir", "--yes", "--project", project)
    execute("ecc", "run", "--project", project, "--workspace", "gcd-gate", "--json")
    verify_stages(project, execute, result)
    safe_report(args.report_dir)
    compliance(snap, data, args.report_dir, result, args, placeopt_version_line)
    require(all(result[name] is True for name in GATES), "incomplete gate results")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-check", action="store_true")
    parser.add_argument("--candidate-dir", type=Path, default=Path("/candidate"))
    parser.add_argument("--report-dir", type=Path, default=Path("/report"))
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=Path("/tmp/ecos-gcd-gate-work"),
    )
    parser.add_argument("--ecosup-bin", type=Path, default=Path("/usr/bin/ecosup"))
    parser.add_argument("--trust-root", type=Path)
    parser.add_argument("--klayout-source-url")
    parser.add_argument("--klayout-source-sha256")
    parser.add_argument("--opensta-source-url")
    parser.add_argument("--opensta-source-sha256")
    parser.add_argument("--allow-insecure-upstream", action="store_true")
    for name in ("channel", "release_tag", "snapshot_digest"):
        parser.add_argument(name, nargs="?")
    args = parser.parse_args()
    for name, url, checksum in (
        ("KLayout", args.klayout_source_url, args.klayout_source_sha256),
        ("OpenSTA", args.opensta_source_url, args.opensta_source_sha256),
    ):
        if (url is not None or checksum is not None) and not (
            args.allow_insecure_upstream and url and SHA.fullmatch(checksum or "")
        ):
            parser.error(
                f"{name} overrides require --allow-insecure-upstream and both source URL and SHA-256"
            )
    if args.self_check:
        self_check(environment())
        return 0
    if None in (args.channel, args.release_tag, args.snapshot_digest):
        parser.error("expected <channel> <release_tag> <snapshot_digest>")
    args.candidate_dir = args.candidate_dir.absolute()
    args.work_dir = args.work_dir.absolute()
    args.ecosup_bin = args.ecosup_bin.absolute()
    if args.trust_root:
        args.trust_root = args.trust_root.absolute()
    report = args.report_dir
    report.mkdir(parents=True, exist_ok=True)
    result = dict.fromkeys(GATES, False)
    result.update(
        snapshot_digest=args.snapshot_digest,
        channel=args.channel,
        release_tag=args.release_tag,
        compatibility={},
        details={},
    )
    try:
        safe_report(report)
        accept(args, result)
        safe_report(report)
    except Exception as exc:  # noqa: BLE001 - keep partial evidence on any gate failure
        result["error"] = f"{type(exc).__name__}: {exc}"
        print("GCD acceptance failed:", result["error"], file=sys.stderr)
    # Atomic replacement also prevents following an existing result symlink.
    require(not report.is_symlink(), "unsafe report directory")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=report, delete=False) as file:
            temporary = Path(file.name)
            json.dump(result, file, indent=2, allow_nan=False)
            file.write("\n")
        os.chmod(file.name, 0o644)
        temporary.replace(report / "result.json")
    except BaseException:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        raise
    if "error" in result:
        return 1
    safe_report(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
