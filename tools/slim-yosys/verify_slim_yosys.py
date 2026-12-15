"""Run the installed wrappers with no inherited tools, libraries or HOME."""

import argparse
import hashlib
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from build_slim_yosys import suite_root

SMOKE = """module smoke(input [3:0] a, b, output [4:0] y);
assign y = (a + b) ^ (a & b);
endmodule
"""


def run(root, work, tool, *args):
    env = {"PATH": "", "LD_LIBRARY_PATH": "", "HOME": str(work), "TMPDIR": str(work), "LC_ALL": "C"}
    result = subprocess.run(
        [root / "bin" / tool, *args],
        env=env,
        cwd=work,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    if result.returncode:
        raise RuntimeError(f"{tool} failed ({result.returncode})\n{result.stdout[-4000:]}")
    return result.stdout


def synth(root, work, top, smoke=False):
    plugin = next(
        p for p in ("slang", "read_slang") if (root / f"share/yosys/plugins/{p}.so").is_file()
    )
    script = (
        f"read_slang --top {top} input.sv; hierarchy -check -top {top}; proc; opt; "
        f"design -save gold; synth -top {top} -noabc; abc -g AND; check -assert; "
        "stat; write_verilog -noattr mapped.v"
    )
    if smoke:
        script += (
            "; rename smoke gate; design -copy-from gold -as orig smoke; "
            "equiv_make orig gate equiv; prep -top equiv; equiv_simple; equiv_status -assert"
        )
    log = run(root, work, "yosys", "-m", plugin, "-p", script)
    netlist = (work / "mapped.v").read_bytes()
    if "ABC RESULTS:" not in log or not netlist:
        raise ValueError(f"{top}: no ABC mapping or netlist")
    print(f"{top} read_slang + ABC OK, netlist sha256={hashlib.sha256(netlist).hexdigest()}")


def verify(root, rtl=None, top=None):
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        print(run(root, work, "yosys", "-V").strip())
        run(root, work, "yosys-abc", "-c", "version")
        (work / "test.tcl").write_text("puts [info patchlevel]\n")
        run(root, work, "yosys", "-c", "test.tcl")
        (work / "input.sv").write_text(SMOKE)
        run(root, work, "yosys", "-p", "read_verilog input.sv; synth -top smoke; check -assert")
        synth(root, work, "smoke", smoke=True)
        if rtl:
            shutil.copyfile(rtl, work / "input.sv")
            synth(root, work, top)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--rtl", type=Path, help="additional self-contained RTL file")
    parser.add_argument("--top")
    args = parser.parse_args()
    if bool(args.rtl) != bool(args.top) or args.top and not re.fullmatch(r"[A-Za-z_]\w*", args.top):
        parser.error("supply both --rtl and a simple --top name")
    with suite_root(args.source) as root:
        verify(root, args.rtl, args.top)
