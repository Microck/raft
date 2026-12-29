"""Verify release binary linkage, format, and baseline CPU ISA compatibility."""

import argparse
from collections import Counter
from pathlib import Path
import platform
import re
import shutil
import struct
import subprocess
import sys

# Disallow x86-64-v3 (AVX/AVX2/BMI1/BMI2/FMA/F16C/MOVBE/LZCNT) instructions so
# binaries run cleanly on older x86-64 CPUs such as Intel Sandy Bridge-E (i7-3820).
# LLVM's AT&T output adds a size suffix that GNU objdump omits (andnl, shlxq).
# Note: GNU objdump prints baseline x86-64 `rep bsf` (f3 0f bc) as `tzcnt`; pre-BMI1
# CPUs ignore the f3 prefix and execute `bsf` identically for non-zero inputs.
X86_V3_MNEMONIC = re.compile(
    r"^\s*[0-9a-f]+:\s+(?:[0-9a-f]{2}\s+)+"
    r"\s*(v(?!err\b|erw\b)[a-z0-9]+|andn|bextr|blsi|blsmsk|blsr|bzhi|"
    r"mulx|pdep|pext|rorx|sarx|shlx|shrx|lzcnt|movbe|fma[a-z0-9]*)[wlq]?\b"
)
INSTRUCTION = re.compile(r"^\s*[0-9a-f]+:\s+[0-9a-f]{2}", re.MULTILINE)
ARM64_DOTPROD_MNEMONIC = re.compile(r"^\s*[0-9a-f]+:\s+[0-9a-f]{8}\s+(?:udot|sdot)\b")


def infer_target(path):
    name = path.name
    for target, expected in [
        ("linux-x64", "raft-linux-x64"),
        ("linux-arm64", "raft-linux-arm64"),
        ("darwin-arm64", "raft-darwin-arm64"),
        ("win32-x64", "raft-win32-x64.exe"),
    ]:
        if name == expected:
            return target
    system = {"Linux": "linux", "Darwin": "darwin", "Windows": "win32"}.get(platform.system())
    machine = {
        "x86_64": "x64",
        "AMD64": "x64",
        "arm64": "arm64",
        "aarch64": "arm64",
    }.get(platform.machine())
    if not system or not machine:
        raise ValueError(f"Cannot infer target for {path}")
    return f"{system}-{machine}"


def require_tool(*names):
    """Return the first installed tool; a missing tool must fail the check, not skip it."""
    for name in names:
        tool = shutil.which(name)
        if tool:
            return tool
    raise ValueError(f"Required inspection tool is missing: {' or '.join(names)}")


def inspect(command):
    try:
        return subprocess.check_output(command, text=True, stderr=subprocess.PIPE)
    except subprocess.CalledProcessError as error:
        raise ValueError(f"{command[0]} failed: {error.stderr.strip()}") from error


def disassemble(tool, path):
    output = inspect([tool, "-d", str(path)])
    if not INSTRUCTION.search(output):
        raise ValueError(f"{tool} produced no disassembly for {path}")
    return output


def check_elf(path, expected_machine, label):
    data = path.read_bytes()
    if len(data) < 64 or data[:4] != b"\x7fELF":
        raise ValueError(f"{path} is not an ELF executable")
    if data[4] != 2 or data[5] != 1:
        raise ValueError(f"{path} is not a 64-bit little-endian ELF executable")
    machine = struct.unpack_from("<H", data, 18)[0]
    if machine != expected_machine:
        raise ValueError(f"{path} has ELF machine {machine}, expected {expected_machine} ({label})")

    readelf = require_tool("readelf")
    segments = inspect([readelf, "-lW", str(path)])
    if re.search(r"^\s*INTERP\b", segments, re.MULTILINE):
        raise ValueError(f"{path} is dynamically linked (PT_INTERP present); expected static musl")
    versions = inspect([readelf, "-VW", str(path)])
    glibc = sorted(set(re.findall(r"GLIBC_[0-9.]+", versions)))
    if glibc:
        raise ValueError(f"{path} references GLIBC versions {glibc}; expected static musl")


def check_x86_isa(path):
    output = disassemble(require_tool("objdump", "llvm-objdump"), path)
    counts = Counter()
    samples = {}
    for line in output.splitlines():
        match = X86_V3_MNEMONIC.match(line)
        if match:
            mnemonic = match.group(1)
            counts[mnemonic] += 1
            samples.setdefault(mnemonic, line.strip())
    if counts:
        top = ", ".join(f"{name}={count}" for name, count in counts.most_common(10))
        sample = next(iter(samples.values()))
        raise ValueError(
            f"{path} contains {sum(counts.values())} x86-64-v3/AVX/BMI/FMA instructions ({top}; e.g. {sample})"
        )


def check_arm64_isa(path):
    native = platform.machine() in {"aarch64", "arm64"}
    tool = require_tool("objdump" if native else "aarch64-linux-gnu-objdump")
    output = disassemble(tool, path)
    hits = [line.strip() for line in output.splitlines() if ARM64_DOTPROD_MNEMONIC.match(line)]
    if hits:
        raise ValueError(f"{path} contains {len(hits)} Armv8.2 dotprod instructions (e.g. {hits[0]})")


def check_macho_arm64(path):
    data = path.read_bytes()
    if len(data) < 32 or data[:4] != b"\xcf\xfa\xed\xfe":
        raise ValueError(f"{path} is not a 64-bit little-endian Mach-O executable")
    cputype = struct.unpack_from("<I", data, 4)[0]
    if cputype != 0x0100000C:
        raise ValueError(f"{path} has Mach-O cputype {hex(cputype)}, expected ARM64 (0x0100000c)")
    # Read the load commands here so the Linux release job can check the Mac binary too.
    dylib_commands = {0xC, 0x80000018, 0x8000001F}  # LC_LOAD_DYLIB, weak, re-export
    offset = 32
    for _ in range(struct.unpack_from("<I", data, 16)[0]):
        command, size = struct.unpack_from("<II", data, offset)
        if command in dylib_commands:
            start = offset + struct.unpack_from("<I", data, offset + 8)[0]
            library = data[start : offset + size].split(b"\0", 1)[0].decode()
            if not library.startswith(("/usr/lib/", "/System/Library/")):
                raise ValueError(f"{path} links non-system dynamic library: {library}")
        offset += size


def check_pe_x64(path):
    data = path.read_bytes()
    if len(data) < 0x40 or data[:2] != b"MZ":
        raise ValueError(f"{path} is not a Windows PE executable")
    pe_offset = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_offset + 6 > len(data) or data[pe_offset : pe_offset + 4] != b"PE\x00\x00":
        raise ValueError(f"{path} has an invalid PE header")
    machine = struct.unpack_from("<H", data, pe_offset + 4)[0]
    if machine != 0x8664:
        raise ValueError(f"{path} has PE machine {hex(machine)}, expected AMD64 (0x8664)")
    check_x86_isa(path)


def verify(path, target):
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError(f"Binary is missing or empty: {path}")
    if target == "linux-x64":
        check_elf(path, 62, "x86-64")
        check_x86_isa(path)
    elif target == "linux-arm64":
        check_elf(path, 183, "aarch64")
        check_arm64_isa(path)
    elif target == "darwin-arm64":
        check_macho_arm64(path)
    elif target == "win32-x64":
        check_pe_x64(path)
    else:
        raise ValueError(f"Unsupported binary target: {target}")
    print(f"Verified {path.name} ({target}, {path.stat().st_size} bytes)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--target", choices=["linux-x64", "linux-arm64", "darwin-arm64", "win32-x64"])
    args = parser.parse_args()
    target = args.target or infer_target(args.binary)
    verify(args.binary, target)


if __name__ == "__main__":
    try:
        main()
    except ValueError as error:
        print(f"verify-binary: {error}", file=sys.stderr)
        sys.exit(1)
