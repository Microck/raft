"""Inspect built release artifacts for local metadata and private path leakage.

This complements a secret scanner and manual history review. It is not a proof
that every possible personal identifier has been removed.
"""

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parent.parent
FORBIDDEN = {".git", ".jj", ".venv", ".ruff_cache", "__pycache__"}
DELETED_MODULES = {
    "raft.py",
    "raft_output.py",
    "raft_files.py",
    "raft_jobs.py",
    "raft_run.py",
    "raft_plugins.py",
    "raft_mcp.py",
}
BINARY_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".woff", ".woff2"}
PRIVATE_TEXT = re.compile(r"/(?:home|Users)/[^\s<>]+|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")


def resolve_cli():
    if os.environ.get("RAFT_CLI"):
        return Path(os.environ["RAFT_CLI"])
    suffix = ".exe" if platform.system() == "Windows" else ""
    return ROOT / f"dist/raft{suffix}"


def package_blood_version():
    text = (ROOT / "package.blood").read_text()
    match = re.search(r'version:\s*"([^"]+)"', text)
    if not match:
        raise ValueError("package.blood has no version")
    return match.group(1)


def core_version():
    text = (ROOT / "src/core.blood").read_text()
    match = re.search(r'pub const VERSION: str = "([^"]+)"', text)
    if not match:
        raise ValueError("src/core.blood has no VERSION")
    return match.group(1)


def platform_asset():
    system = {"Linux": "linux", "Darwin": "darwin", "Windows": "win32"}.get(platform.system())
    machine = {
        "x86_64": "x64",
        "AMD64": "x64",
        "arm64": "arm64",
        "aarch64": "arm64",
    }.get(platform.machine())
    if not system or not machine:
        raise ValueError(f"Unsupported release platform: {platform.system()} {platform.machine()}")
    suffix = ".exe" if system == "win32" else ""
    return f"raft-{system}-{machine}{suffix}"


ASSET_NAME = re.compile(r"^raft-(?:(?:linux|darwin)-(?:x64|arm64)|win32-x64\.exe)$")


def bundled_binaries(asset_name, cli):
    """Include the host CLI and any architecture binaries staged for release."""
    binaries = {asset_name: cli}
    for directory in (ROOT / "cli-assets", ROOT / "dist"):
        if not directory.is_dir():
            continue
        for path in sorted(directory.iterdir()):
            if path.is_file() and ASSET_NAME.fullmatch(path.name) and path.name not in binaries:
                binaries[path.name] = path
    return binaries


def stage_package(stage, binaries):
    stage.mkdir(parents=True)
    shutil.copy2(ROOT / "package.json", stage / "package.json")
    (stage / "bin").mkdir()
    shutil.copy2(ROOT / "bin/raft.js", stage / "bin/raft.js")
    for name, source in binaries.items():
        shutil.copy2(source, stage / "bin" / name)
        if not name.endswith(".exe"):
            (stage / "bin" / name).chmod(0o755)
    for name in ["LICENSE", "README.md"]:
        shutil.copy2(ROOT / name, stage / name)
    for directory in ["deploy", "docs", "images/incus"]:
        shutil.copytree(ROOT / directory, stage / directory)
    (stage / "skills/raft-cli").mkdir(parents=True)
    shutil.copy2(ROOT / "skills/raft-cli/SKILL.md", stage / "skills/raft-cli/SKILL.md")
    (stage / ".github/assets").mkdir(parents=True)
    shutil.copy2(ROOT / ".github/assets/raft-logo.png", stage / ".github/assets/raft-logo.png")


def inspect_tarball(tarball, binaries, version):
    expected_binaries = {f"package/bin/{name}": path for name, path in binaries.items()}
    with tarfile.open(tarball) as archive:
        names = set()
        for member in archive.getmembers():
            if not member.isfile():
                raise ValueError("Unexpected npm archive member: " + member.name)
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or FORBIDDEN.intersection(path.parts):
                raise ValueError("Private metadata or unsafe archive member: " + member.name)
            if path.suffix == ".pyc":
                raise ValueError("Compiled cache in release: " + member.name)
            if path.name in DELETED_MODULES or (
                len(path.parts) == 2 and re.fullmatch(r"raft.*\.py", path.name)
            ):
                raise ValueError("Python CLI module in release: " + member.name)
            content = archive.extractfile(member).read()
            if member.name in expected_binaries:
                if content != expected_binaries[member.name].read_bytes():
                    raise ValueError("npm binary differs from built CLI: " + member.name)
            elif member.name.startswith("package/bin/raft-"):
                raise ValueError("Unexpected npm binary: " + member.name)
            elif path.suffix not in BINARY_SUFFIXES:
                match = PRIVATE_TEXT.search(content.decode("utf-8", errors="replace"))
                if match:
                    raise ValueError("Private path or email in release member: " + member.name)
            names.add(member.name)
            if member.name == "package/package.json":
                metadata = json.loads(content)
                if metadata["version"] != version:
                    raise ValueError("npm package version differs from release version")
    required = {
        "package/package.json",
        "package/bin/raft.js",
        *expected_binaries,
        "package/LICENSE",
        "package/README.md",
        "package/deploy/deploy.py",
        "package/images/incus/AGENTS.md",
        "package/images/incus/build.sh",
        "package/docs/incus.example.json",
        "package/skills/raft-cli/SKILL.md",
        "package/.github/assets/raft-logo.png",
    }
    if not required <= names:
        missing = ", ".join(sorted(required - names))
        raise ValueError("npm package lacks required runtime files: " + missing)


def write_checksums(dist, names):
    lines = []
    for name in names:
        digest = hashlib.sha256((dist / name).read_bytes()).hexdigest()
        lines.append(f"{digest}  {name}\n")
    checksums = dist / "SHA256SUMS"
    checksums.write_text("".join(lines))
    return checksums


def verify_checksums(dist, checksums):
    for line in checksums.read_text().splitlines():
        digest, name = line.split("  ", 1)
        if hashlib.sha256((dist / name).read_bytes()).hexdigest() != digest:
            raise ValueError("SHA256SUMS mismatch for " + name)


def verify_cli(executable, directory, version):
    version_output = subprocess.check_output([str(executable), "--version"], cwd=directory, text=True)
    if version_output.strip() != version:
        raise ValueError("Installed CLI version differs from release source")
    for command in [["--help"], ["upload", "--help"], ["new", "--help"], ["prune", "--help"]]:
        output = subprocess.check_output([str(executable), *command], cwd=directory, text=True)
        if command[0] == "upload" and "--recursive" not in output:
            raise ValueError("Installed CLI lacks recursive transfers")
        if command[0] == "new" and "--disposable" not in output:
            raise ValueError("Installed CLI lacks disposable lifecycle")
    invalid = subprocess.run([str(executable), "new", "--from"], cwd=directory, capture_output=True)
    if invalid.returncode != 2:
        raise ValueError("Installed CLI did not preserve argument-error exit status")


def main():
    cli = resolve_cli()
    is_windows = platform.system() == "Windows"
    if not cli.is_file() or (not is_windows and not os.access(cli, os.X_OK)):
        raise ValueError(f"Build the CLI first with `blood build --release -o dist/raft`: {cli}")
    npm = shutil.which("npm")
    if not npm:
        raise ValueError("npm is required to build and verify the release archive")
    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    version = package_blood_version()
    if json.loads((ROOT / "package.json").read_text())["version"] != version:
        raise ValueError("npm version differs from package.blood version")
    if core_version() != version:
        raise ValueError("src/core.blood VERSION differs from package.blood version")
    reported = subprocess.check_output([str(cli), "--version"], text=True).strip()
    if reported != version:
        raise ValueError("Built CLI version differs from package.blood version")
    asset_name = platform_asset()
    asset_path = dist / asset_name
    if cli.resolve() != asset_path.resolve():
        shutil.copy2(cli, asset_path)
    if not is_windows:
        asset_path.chmod(0o755)
    binaries = bundled_binaries(asset_name, cli)
    for stale in dist.glob("microck-raft-*.tgz"):
        stale.unlink()
    with tempfile.TemporaryDirectory(prefix="raft-release-") as work:
        stage = Path(work) / "package"
        stage_package(stage, binaries)
        packed = json.loads(
            subprocess.check_output(
                [npm, "pack", "--json", "--ignore-scripts", "--pack-destination", str(dist)],
                cwd=stage,
                text=True,
            )
        )[0]
        tarball = dist / packed["filename"]
        inspect_tarball(tarball, binaries, version)
        checksums = write_checksums(dist, [asset_name, tarball.name])
        verify_checksums(dist, checksums)
        with tempfile.TemporaryDirectory(prefix="raft-npm-") as prefix:
            subprocess.run(
                [npm, "install", "--global", "--prefix", prefix, "--ignore-scripts", str(tarball)],
                cwd=prefix,
                check=True,
                capture_output=True,
            )
            installed = Path(prefix) / ("raft.cmd" if is_windows else "bin/raft")
            verify_cli(installed, prefix, version)
    print(f"Release binary, npm archive and isolated installation passed ({version}, {', '.join(sorted(binaries))})")


if __name__ == "__main__":
    main()
