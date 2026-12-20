"""Publish the exact bootstrap pair staged for GitHub Pages."""

from pathlib import Path

from envelope import load
from objects import hash_stream
from publish import MIRRORS, promote


def publish_bootstrap(site):
    binary = site / "v1/bootstrap/ecosup-linux-x86_64"
    checksum = binary.with_suffix(".sha256")
    with binary.open("rb") as stream:
        info = hash_stream(stream)
    expected = f"{info['archive_sha256']}  {binary.name}\n".encode()
    if not info["size"] or checksum.read_bytes() != expected:
        raise ValueError("invalid bootstrap binary or checksum")
    promote(site, [binary, checksum], load(MIRRORS))


if __name__ == "__main__":
    publish_bootstrap(Path("site"))
