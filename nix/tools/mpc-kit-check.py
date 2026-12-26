"""Check the exact mpc-user-kit archive before committing or publishing an MPC66 lock."""

import argparse
import ast
import hashlib
import json
import re
import subprocess
import tarfile
from pathlib import Path


def verify_contract(source):
    # Read literal module constants without executing code from the candidate.
    module = ast.parse(source)
    for name, expected in (("INTERFACE", "mpc66-v1"), ("IO_WIDTH", 66)):
        stores = [
            node
            for node in ast.walk(module)
            if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Store)
        ]
        # The original MPC66 kit declares its port widths inline.
        if not stores and name == "IO_WIDTH":
            continue
        literals = [
            stmt.value.value
            for stmt in module.body
            if isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and stmt.targets[0].id == name
            and isinstance(stmt.value, ast.Constant)
        ]
        if len(stores) != 1 or len(literals) != 1:
            raise ValueError(f"mpc66_v1 requires one literal {name} = {expected!r} declaration")
        if literals[0] != expected:
            raise ValueError(f"mpc66_v1 requires {name} = {expected!r}, got {literals[0]!r}")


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
