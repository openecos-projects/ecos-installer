"""Check the exact mpc-user-kit archive before committing or publishing an MPC66 lock."""

import argparse
import ast
import hashlib
import json
import re
import subprocess
import tarfile
from pathlib import Path


EXPECTED_PORTS = {
    "clock": ("In", 1),
    "reset": ("In", 1),
    "io_in": ("In", 66),
    "io_out": ("Out", 66),
    "io_oe": ("Out", 66),
}


def _single_literal_assignment(module, name, expected_type):
    stores = [
        node
        for node in ast.walk(module)
        if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Store)
    ]
    if not stores:
        return None
    literals = [
        stmt.value.value
        for stmt in module.body
        if isinstance(stmt, ast.Assign)
        and len(stmt.targets) == 1
        and isinstance(stmt.targets[0], ast.Name)
        and stmt.targets[0].id == name
        and isinstance(stmt.value, ast.Constant)
        and type(stmt.value.value) is expected_type
    ]
    if len(stores) != 1 or len(literals) != 1:
        raise ValueError(f"mpc66_v1 requires one literal {name} declaration")
    return literals[0]


def _resolve_port_width(node, io_width):
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    if isinstance(node, ast.Name) and node.id == "IO_WIDTH" and io_width is not None:
        return io_width
    raise ValueError("mpc66_v1 requires literal integer or IO_WIDTH port widths in PORTS")


def _verify_ports(module, io_width):
    stores = [
        node
        for node in ast.walk(module)
        if isinstance(node, ast.Name) and node.id == "PORTS" and isinstance(node.ctx, ast.Store)
    ]
    dicts = [
        stmt.value
        for stmt in module.body
        if isinstance(stmt, ast.Assign)
        and len(stmt.targets) == 1
        and isinstance(stmt.targets[0], ast.Name)
        and stmt.targets[0].id == "PORTS"
        and isinstance(stmt.value, ast.Dict)
    ]
    if len(stores) != 1 or len(dicts) != 1:
        raise ValueError("mpc66_v1 requires one literal PORTS dictionary declaration")
    ports_node = dicts[0]
    parsed = {}
    for key_node, val_node in zip(ports_node.keys, ports_node.values, strict=True):
        if key_node is None or not (
            isinstance(key_node, ast.Constant) and type(key_node.value) is str
        ):
            raise ValueError("mpc66_v1 requires literal string keys in PORTS")
        port_name = key_node.value
        if port_name in parsed:
            raise ValueError(f"mpc66_v1 forbids duplicate port {port_name!r} in PORTS")
        if not isinstance(val_node, ast.Tuple) or len(val_node.elts) != 2:
            raise ValueError(f"mpc66_v1 requires (direction, width) tuple for port {port_name!r}")
        dir_node, width_node = val_node.elts
        if not (isinstance(dir_node, ast.Constant) and type(dir_node.value) is str):
            raise ValueError(f"mpc66_v1 requires literal string direction for port {port_name!r}")
        parsed[port_name] = (dir_node.value, _resolve_port_width(width_node, io_width))
    if parsed != EXPECTED_PORTS:
        raise ValueError(f"mpc66_v1 requires PORTS = {EXPECTED_PORTS!r}, got {parsed!r}")


def verify_contract(source):
    # Read literal module constants and PORTS declarations without executing code from the candidate.
    module = ast.parse(source)
    interface = _single_literal_assignment(module, "INTERFACE", str)
    if interface is None:
        raise ValueError("mpc66_v1 requires one literal INTERFACE = 'mpc66-v1' declaration")
    if interface != "mpc66-v1":
        raise ValueError(f"mpc66_v1 requires INTERFACE = 'mpc66-v1', got {interface!r}")
    io_width = _single_literal_assignment(module, "IO_WIDTH", int)
    if io_width is not None and io_width != 66:
        raise ValueError(f"mpc66_v1 requires IO_WIDTH = 66, got {io_width!r}")
    _verify_ports(module, io_width)


def verify(entry, archive=None):
    rev = entry["version"]
    url = entry["src"]["url"]
    sha = entry["sha256_hex"]
    if not re.fullmatch(r"[0-9a-f]{40}", rev) or url != (
        f"https://github.com/openecos-projects/mpc-user-kit/archive/{rev}.tar.gz"
    ):
        raise ValueError("mpc66_v1 requires an exact GitHub commit archive")
    if archive is None:
        output = subprocess.check_output(["nix-prefetch-url", "--print-path", url, sha], text=True)
        archive = Path(output.splitlines()[-1])
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != sha:
            raise ValueError("archive SHA-256 differs from lock")
    path = f"mpc-user-kit-{rev}/src/mpc_macro/macro_contract.py"
    with tarfile.open(archive, "r:gz") as kit:
        matches = [member for member in kit if member.name == path]
        if len(matches) != 1 or not matches[0].isfile():
            raise ValueError(f"expected one regular file at {path}")
        verify_contract(kit.extractfile(matches[0]).read())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("locks", type=Path)
    parser.add_argument("--archive", type=Path)
    args = parser.parse_args()
    try:
        verify(json.loads(args.locks.read_text())["mpc-user-kit"], args.archive)
    except (OSError, SyntaxError, ValueError, tarfile.TarError) as error:
        raise SystemExit(f"mpc-user-kit: {error}") from error
