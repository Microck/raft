"""Exercise self-update and the passive release notice without GitHub or npmjs.

A local HTTP server plays the GitHub releases API and release assets. The compiled
CLI is run against it for version parsing, install-channel classification, npm and
binary updates, --check and the passive notice.
"""

import hashlib
import http.server
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parent.parent


def resolve_cli():
    if os.environ.get("RAFT_CLI"):
        return os.environ["RAFT_CLI"]
    built = ROOT / "dist/raft"
    if built.exists():
        return str(built)
    found = shutil.which("raft")
    if found:
        return found
    raise RuntimeError("Build the CLI with `blood build --release -o dist/raft` or set RAFT_CLI")


RAFT_CLI = resolve_cli()
CLI = [RAFT_CLI]
CURRENT = subprocess.check_output([RAFT_CLI, "--version"], text=True).strip()
UPDATE_CHECK_TIMEOUT = 2
NEXT = "99.0.0"
# These checks own the notice setting; CI may disable it for the other suites.
os.environ.pop("RAFT_NO_UPDATE_CHECK", None)


class Releases(http.server.BaseHTTPRequestHandler):
    """Serve fixed bytes per path and record every request."""

    routes = {}
    requests = []
    delay = 0

    def do_GET(self):
        Releases.requests.append(self.path)
        time.sleep(Releases.delay)
        body = Releases.routes.get(self.path)
        if body is None:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *arguments):
        pass


def serve_release(base, version, asset, checksums):
    """Publish a GitHub-style release whose SHA256SUMS text is chosen by the caller."""
    tag = "v" + version
    assets = {asset.name: asset.read_bytes(), "SHA256SUMS": checksums.encode()}
    metadata = {
        "tag_name": tag,
        "html_url": f"{base}/releases/tag/{tag}",
        "assets": [
            {"name": name, "browser_download_url": f"{base}/assets/{tag}/{name}"} for name in assets
        ],
    }
    for name, content in assets.items():
        Releases.routes[f"/assets/{tag}/{name}"] = content
    Releases.routes["/api/latest"] = Releases.routes[f"/api/tags/{tag}"] = json.dumps(
        metadata
    ).encode()


def blood_cli(*arguments, env=None, timeout=30):
    return subprocess.run(
        [*CLI, *arguments],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def verify_versions_blood():
    version = blood_cli("--version")
    assert version.returncode == 0 and version.stdout.strip() == CURRENT, version
    same = blood_cli("self-update", "--version", CURRENT)
    assert same.returncode == 0 and "already installed" in same.stdout, same
    prefixed = blood_cli("self-update", "--version", "v" + CURRENT)
    assert prefixed.returncode == 0 and "already installed" in prefixed.stdout, prefixed
    for text in ["1.2", "1.2.3-rc1", "", "v1.2.3.4", " 1.2.3", "1.2.3\n", "latest"]:
        rejected = blood_cli("self-update", "--version", text)
        assert rejected.returncode == 2, (text, rejected)
    print("Release version parsing and numeric comparison passed", flush=True)


def verify_channels_blood(work):
    env = {**os.environ, "RAFT_RELEASES_API": "http://127.0.0.1:9/api"}
    checkout = work / "blood-checkout"
    checkout.mkdir(parents=True)
    (checkout / ".git").mkdir()
    binary = checkout / "raft"
    shutil.copy2(RAFT_CLI, binary)
    binary.chmod(0o755)
    source = subprocess.run([str(binary), "self-update"], env=env, capture_output=True, text=True)
    assert source.returncode == 1 and "source checkout" in source.stderr, source
    loose = work / "loose"
    loose.mkdir(parents=True)
    other = loose / "other"
    shutil.copy2(RAFT_CLI, other)
    other.chmod(0o755)
    refused = subprocess.run([str(other), "self-update"], env=env, capture_output=True, text=True)
    assert refused.returncode == 1 and "neither" in refused.stderr, refused
    uv = work / "tools/raft"
    (uv / "bin").mkdir(parents=True)
    (uv / "uv-receipt.toml").touch()
    uv_binary = uv / "bin/raft"
    shutil.copy2(RAFT_CLI, uv_binary)
    uv_binary.chmod(0o755)
    uv_refused = subprocess.run(
        [str(uv_binary), "self-update"], env=env, capture_output=True, text=True
    )
    assert uv_refused.returncode == 1 and "uv tool" in uv_refused.stderr, uv_refused
    print("Checkout, unknown, uv tool and binary install layouts are classified", flush=True)


def platform_asset():
    system = {"Linux": "linux", "Darwin": "darwin", "Windows": "win32"}.get(platform.system())
    machine = {
        "x86_64": "x64",
        "AMD64": "x64",
        "arm64": "arm64",
        "aarch64": "arm64",
    }.get(platform.machine())
    if not system or not machine:
        raise RuntimeError(f"Unsupported platform: {platform.system()} {platform.machine()}")
    suffix = ".exe" if system == "win32" else ""
    return f"raft-{system}-{machine}{suffix}"


def verify_binary_update(work, base):
    bin_dir = work / "binary"
    bin_dir.mkdir(parents=True)
    exe = bin_dir / "raft"
    shutil.copy2(RAFT_CLI, exe)
    exe.chmod(0o755)
    next_script = "#!/bin/sh\nif [ \"$1\" = \"--version\" ]; then echo 99.0.0; fi\n"
    asset = work / platform_asset()
    asset.write_text(next_script)
    digest = hashlib.sha256(asset.read_bytes()).hexdigest()
    env = {**os.environ, "RAFT_RELEASES_API": base + "/api", "HOME": str(work / "home")}
    serve_release(base, NEXT, asset, f"{'0' * 64}  {asset.name}\n")
    rejected = subprocess.run([str(exe), "self-update"], env=env, capture_output=True, text=True)
    assert rejected.returncode == 1 and "does not match the release SHA256SUMS" in rejected.stderr, (
        rejected
    )
    assert subprocess.check_output([str(exe), "--version"], text=True).strip() == CURRENT
    serve_release(base, NEXT, asset, f"{digest}  {asset.name}\n")
    updated = subprocess.run([str(exe), "self-update"], env=env, capture_output=True, text=True)
    assert updated.returncode == 0, updated
    assert updated.stdout.splitlines()[0] == f"raft {CURRENT} -> {NEXT}", updated.stdout
    assert "Verified" in updated.stderr, updated.stderr
    assert exe.read_text() == next_script
    assert subprocess.check_output([str(exe), "--version"], text=True).strip() == NEXT
    print("Binary channel update, SHA256SUMS refusal and version verification passed", flush=True)


def verify_npm_update(work, base, dummy):
    prefix = work / "npm"
    pkg = prefix / "lib/node_modules/@microck/raft"
    (pkg / "bin").mkdir(parents=True)
    (prefix / "bin").mkdir(parents=True)
    exe = pkg / "bin" / platform_asset()
    shutil.copy2(RAFT_CLI, exe)
    exe.chmod(0o755)
    raft_js = pkg / "bin/raft.js"
    raft_js.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = \"--version\" ]; then\n"
        "  cat \"$(dirname \"$0\")/../lib/node_modules/@microck/raft/version\"\n"
        "fi\n"
    )
    raft_js.chmod(0o755)
    (pkg / "version").write_text(CURRENT + "\n")
    (prefix / "bin/raft").symlink_to("../lib/node_modules/@microck/raft/bin/raft.js")
    fakebin = work / "fakebin"
    fakebin.mkdir(parents=True)
    npm = fakebin / "npm"
    npm.write_text(
        "#!/bin/sh\n"
        "prefix=\"\"\n"
        "target=\"\"\n"
        "while [ $# -gt 0 ]; do\n"
        "  case \"$1\" in\n"
        "    --prefix) prefix=\"$2\"; shift 2 ;;\n"
        "    @microck/raft@*) target=\"${1#@microck/raft@}\"; shift ;;\n"
        "    *) shift ;;\n"
        "  esac\n"
        "done\n"
        "echo \"npm installing $target into $prefix\"\n"
        "printf '%s\\n' \"$target\" > \"$prefix/lib/node_modules/@microck/raft/version\"\n"
    )
    npm.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{fakebin}:/usr/bin:/bin",
        "RAFT_RELEASES_API": base + "/api",
        "HOME": str(work / "home"),
    }
    serve_release(base, NEXT, dummy, "")
    updated = subprocess.run([str(exe), "self-update"], env=env, capture_output=True, text=True)
    assert updated.returncode == 0, updated
    assert updated.stdout.splitlines()[0] == f"raft {CURRENT} -> {NEXT}", updated.stdout
    assert f"npm installing {NEXT} into {prefix}" in updated.stderr, updated.stderr
    assert (pkg / "version").read_text() == NEXT + "\n"
    assert subprocess.check_output([str(prefix / "bin/raft"), "--version"], text=True).strip() == NEXT
    print("npm global channel update and installed version verification passed", flush=True)


def verify_check_blood(base, dummy):
    with tempfile.TemporaryDirectory() as cache:
        env = {**os.environ, "XDG_CACHE_HOME": cache, "RAFT_RELEASES_API": base + "/api"}
        serve_release(base, NEXT, dummy, "")
        newer = blood_cli("self-update", "--check", env=env)
        assert newer.returncode == 100, newer
        assert f"raft {NEXT} is available (you have {CURRENT})" in newer.stdout, newer
        serve_release(base, CURRENT, dummy, "")
        current = blood_cli("self-update", "--check", env=env)
        assert current.returncode == 0 and "up to date" in current.stdout, current
    print("self-update --check exit status passed", flush=True)


def verify_notice_blood(work, base, dummy):
    serve_release(base, NEXT, dummy, "")
    expected = f"raft {NEXT} is available (you have {CURRENT}). Run: raft self-update\n"
    api = base + "/api"
    home = work / "blood-home"
    config = home / ".config/raft/incus.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"lab": {"ssh": "lab-host"}}))
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("XDG_CACHE_HOME", "RAFT_NO_UPDATE_CHECK", "RAFT_RELEASES_API")
    }
    env.update({"HOME": str(home), "RAFT_RELEASES_API": api})
    with tempfile.TemporaryDirectory() as cache:
        env["XDG_CACHE_HOME"] = cache
        cached = Path(cache) / "raft/update.json"
        Releases.requests.clear()
        listing = blood_cli("locations", env=env)
        assert listing.stdout == '{"location": "lab", "default": true, "note": ""}\n', listing
        assert listing.stderr == expected, listing
        assert Releases.requests == ["/api/latest"], Releases.requests
        again = blood_cli("locations", env=env)
        assert again.stderr == "" and len(Releases.requests) == 1, again
        skipped = blood_cli("self-update", "--version", CURRENT, env=env)
        assert skipped.stderr == "", skipped
        cached.write_text("not json")
        disabled = blood_cli("locations", env={**env, "RAFT_NO_UPDATE_CHECK": "1"})
        assert disabled.stderr == "" and len(Releases.requests) == 1, disabled
        fresh = blood_cli("locations", env=env)
        assert fresh.stderr == expected and len(Releases.requests) == 2, fresh
        cached.write_text(json.dumps({"checkedAt": time.time() - 25 * 3600}))
        unreachable = blood_cli("locations", env={**env, "RAFT_RELEASES_API": "http://127.0.0.1:9/api"})
        assert unreachable.stderr == "", unreachable
        assert time.time() - json.loads(cached.read_text())["checkedAt"] < 60
        quiet = blood_cli("locations", env=env)
        assert quiet.stderr == "" and len(Releases.requests) == 2, quiet
        cached.unlink()
        Releases.delay = 5
        try:
            started = time.monotonic()
            hanging = blood_cli("locations", env=env)
            seconds = time.monotonic() - started
        finally:
            Releases.delay = 0
        assert hanging.stderr == "" and seconds < UPDATE_CHECK_TIMEOUT + 1, (hanging, seconds)
    failed = blood_cli("note", "missing", "x", env=env)
    assert failed.returncode == 1 and failed.stderr.endswith(expected), failed
    again_failed = blood_cli("note", "missing", "x", env=env)
    assert again_failed.returncode == 1 and not again_failed.stderr.endswith(expected), again_failed
    for response in [
        blood_cli("locations", env={**env, "RAFT_NO_UPDATE_CHECK": "1"}),
        blood_cli("--version", env=env),
        blood_cli("self-update", "--version", CURRENT, env=env),
    ]:
        assert response.returncode == 0 and response.stderr == "", response
    print("Passive notice throttling, opt-out, failures and stderr-only output passed", flush=True)


def main():
    verify_versions_blood()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Releases)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with tempfile.TemporaryDirectory(prefix="raft-self-update-") as directory:
            work = Path(directory).resolve()
            verify_channels_blood(work)
            dummy = work / platform_asset()
            dummy.write_bytes(b"")
            verify_binary_update(work, base)
            verify_npm_update(work, base, dummy)
            verify_check_blood(base, dummy)
            verify_notice_blood(work, base, dummy)
    finally:
        server.shutdown()
    print("Self-update channels, checksums, --check and passive notice passed", flush=True)


if __name__ == "__main__":
    main()
