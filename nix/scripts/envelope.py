"""ECOS v1 signed metadata. Requires OpenSSL 3 (Ed25519 one-shot pkeyutl)."""

import argparse
import base64
import hashlib
import json
import re
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path


def canonical(value):
    # v1 uses integral sizes/versions, no floating point metadata.
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def load(path):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate JSON key")
        return obj

    return json.loads(Path(path).read_bytes(), object_pairs_hook=unique)


def write(path, obj, *, immutable=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = canonical(obj) + b"\n"
    if immutable and path.exists():
        if path.read_bytes() != data:
            raise ValueError(f"immutable path already exists: {path}")
        return
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def stamp(time):
    return time.isoformat().replace("+00:00", "Z")


def revision(previous, time):
    return {
        "version": max(int(time.strftime("%Y%m%d01")), previous + 1),
        "published_at": stamp(time),
        "expires_at": stamp(time + timedelta(days=31)),
    }


def role_for(kind, payload):
    if kind == "mirrors" and "regions" in payload and "mirrors" in payload:
        return "mirrors"
    if (kind == "channel" and "latest" in payload) or (
        kind == "snapshot" and "components" in payload
    ):
        return {"alpha": "stable", "stable": "stable", "nightly": "nightly"}[payload["channel"]]
    raise ValueError("wrong payload kind")


def public_key(root, key_id, role):
    keys = root["keys"]
    key = keys[key_id]
    if key_id in root.get("revoked_key_ids", []) or key["role"] != role:
        raise ValueError("revoked or wrong signing role")
    raw = base64.b64decode(key["public_key"], validate=True)
    if len(raw) != 32 or any(
        k["role"] != role and k["public_key"] == key["public_key"] for k in keys.values()
    ):
        raise ValueError("invalid or shared role key")
    # SubjectPublicKeyInfo with the id-Ed25519 algorithm identifier.
    return bytes.fromhex("302a300506032b6570032100") + raw


def ed25519(payload, *, private=None, public=None, signature=None):
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "payload"
        src.write_bytes(canonical(payload))
        cmd = ["openssl", "pkeyutl", "-rawin", "-in", str(src)]
        if private is not None:
            return subprocess.check_output(cmd + ["-sign", "-inkey", str(private)])
        pub, sig = Path(tmp) / "key", Path(tmp) / "sig"
        pub.write_bytes(public)
        sig.write_bytes(signature)
        check = subprocess.run(
            cmd
            + ["-verify", "-pubin", "-keyform", "DER", "-inkey", str(pub), "-sigfile", str(sig)],
            capture_output=True,
            check=False,
        )
        if check.returncode or len(signature) != 64:
            raise ValueError("invalid Ed25519 signature")


def verify(doc, root, kind, role, *, floor=0, allow_expired=False):
    payload = doc["payload"]
    if doc["schema_version"] != 1 or doc["kind"] != kind or role_for(kind, payload) != role:
        raise ValueError("incorrect envelope, channel or signing role")
    for entry in doc["signatures"]:
        if entry["role"] != role or entry["alg"] != "ed25519":
            continue
        try:
            pub = public_key(root, entry["key_id"], role)
            ed25519(payload, public=pub, signature=base64.b64decode(entry["sig"], validate=True))
        except (KeyError, ValueError):
            continue
        break
    else:
        raise ValueError("no trusted Ed25519 signature")
    published = datetime.fromisoformat(payload["published_at"])
    if published > now() + timedelta(minutes=5):
        raise ValueError("future metadata")
    if kind != "snapshot":
        expires = datetime.fromisoformat(payload["expires_at"])
        if expires <= published or (not allow_expired and expires <= now()):
            raise ValueError("expired metadata")
        if type(payload["version"]) is not int or payload["version"] <= floor:
            raise ValueError("metadata rollback")
    return payload


def sign(kind, payload, root, key_id, private, *, floor=0):
    role = role_for(kind, payload)
    public_key(root, key_id, role)
    sig = ed25519(payload, private=private)
    doc = {
        "schema_version": 1,
        "kind": kind,
        "payload": payload,
        "signatures": [
            {
                "key_id": key_id,
                "role": role,
                "alg": "ed25519",
                "sig": base64.b64encode(sig).decode(),
            }
        ],
    }
    verify(doc, root, kind, role, floor=floor)
    return doc


def read_snapshot(site, latest, root, role):
    sha = latest["snapshot_digest"]
    if (
        not re.fullmatch("[0-9a-f]{64}", sha)
        or latest["snapshot_path"] != f"v1/snapshots/{sha}.json"
    ):
        raise ValueError("invalid snapshot path")
    snap = verify(load(site / latest["snapshot_path"]), root, "snapshot", role)
    if digest(snap) != sha or latest["tag"] != snap["release_tag"]:
        raise ValueError("snapshot pointer mismatch")
    return snap


def read_channel(site, channel, root, *, allow_expired=False):
    role = "nightly" if channel == "nightly" else "stable"
    path = site / f"v1/channels/{channel}.json"
    pointer = verify(load(path), root, "channel", role, allow_expired=allow_expired)
    latest = pointer["latest"]
    snap = read_snapshot(site, latest, root, role)
    if pointer["channel"] != snap["channel"] or any(
        latest[key] != snap["compatibility"][key] for key in ("ecc_commit", "ecc_version")
    ):
        raise ValueError("snapshot pointer mismatch")
    return pointer, snap


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["sign", "verify"])
    parser.add_argument("kind", choices=["channel", "snapshot", "mirrors"])
    parser.add_argument("role", choices=["stable", "nightly", "mirrors"])
    parser.add_argument("file", type=Path)
    parser.add_argument("--trust-root", required=True, type=Path)
    parser.add_argument("--floor", type=int, default=0)
    parser.add_argument("--key-id")
    parser.add_argument("--private", type=Path)
    args = parser.parse_args()
    obj, root = load(args.file), load(args.trust_root)
    if args.mode == "sign":
        if not args.private or not args.key_id or role_for(args.kind, obj) != args.role:
            parser.error("provide matching role, --private and --key-id")
        obj = sign(args.kind, obj, root, args.key_id, args.private, floor=args.floor)
        print(canonical(obj).decode())
    else:
        print(digest(verify(obj, root, args.kind, args.role, floor=args.floor)))
