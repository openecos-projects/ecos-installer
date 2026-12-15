"""Compare five codecs on identical tar bytes, checking every round trip."""

import argparse
import bz2
import os
import resource
import shutil
import subprocess
import tempfile
from pathlib import Path
from time import perf_counter

from ecos_archive import entries, pack, sha256, staging, write_json

FORMATS = {
    "tar.bz2": ["bzip2", "-9"],
    **{f"tar.zst -{level}": ["zstd", "-q", "-T1", f"-{level}"] for level in (3, 10, 19)},
    "tar.xz": ["xz", "-T1", "-6"],
}


def timed(command, src, dest):
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    start = perf_counter()
    with dest.open("wb") as f:
        subprocess.run(
            [*command, "-c", str(src)], stdout=f, check=True, env={"PATH": os.environ["PATH"]}
        )
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu = after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime
    return round(perf_counter() - start, 4), round(cpu, 4)


def benchmark(source, out, mbps):
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        tar = Path(tmp) / "source.tar"
        if source.is_dir():
            pack(source, entries(source), tar, readonly=True)
        elif source.name.endswith(".tar.bz2"):
            with bz2.open(source) as f, tar.open("wb") as dst:
                shutil.copyfileobj(f, dst, length=1024**2)
        else:
            pack(source.parent, [source.name], tar, readonly=True)
        digest = sha256(tar)
        rows = []
        report = [
            f"# {source.name} ({tar.stat().st_size} tar bytes)",
            "",
            f"| Format | Bytes | Compress s | Decode + write s | Decode CPU s | {mbps:g} Mbit/s estimate s |",
            "|---|---:|---:|---:|---:|---:|",
        ]
        for label, command in FORMATS.items():
            archive, decoded = Path(tmp) / "encoded", Path(tmp) / "decoded"
            compress, cpu = timed(command, tar, archive)
            decode, dec_cpu = timed([command[0], "-d"], archive, decoded)
            if sha256(decoded) != digest:
                raise ValueError(f"round-trip mismatch: {label}")
            size = archive.stat().st_size
            download = round(size * 8 / (mbps * 1e6), 4)
            rows.append(
                dict(
                    format=label,
                    size=size,
                    compression_s=compress,
                    compression_cpu_s=cpu,
                    decompression_s=decode,
                    decompression_cpu_s=dec_cpu,
                    estimated_download_s=download,
                )
            )
            report.append(f"| {label} | {size} | {compress} | {decode} | {dec_cpu} | {download} |")
        write_json(
            out / "benchmark.json",
            dict(
                input=source.name,
                tar_sha256=digest,
                tar_size=tar.stat().st_size,
                mbps=mbps,
                results=rows,
            ),
        )
        (out / "benchmark.md").write_text("\n".join(report) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="derived tar.bz2, directory or individual sample")
    parser.add_argument("output", type=Path)
    parser.add_argument("--mbps", type=float, default=100)
    args = parser.parse_args()
    if args.mbps <= 0:
        parser.error("--mbps must be positive")
    if args.source.is_dir() and args.output.resolve().is_relative_to(args.source.resolve()):
        parser.error("output must be outside the input directory")
    with staging(args.output) as out:
        benchmark(args.source.resolve(), out, args.mbps)
