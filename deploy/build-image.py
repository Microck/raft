"""Build a pinned Raft development template from a published Incus base image."""

import argparse
import json
from pathlib import Path
import re
import shlex
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
from deploy import ROOT, copy, host_architecture, hosts, prepare_image_cache, remote  # noqa: E402


def build(host, alias, *, image_type="container"):
    """Build and publish a native image under a new alias, returning its fingerprint."""
    architecture = host_architecture(host)
    vm = image_type == "virtual-machine"
    vm_flag = " --vm" if vm else ""
    builder = "raft-vm-builder-" + uuid.uuid4().hex[:8] if vm else "raft-builder"
    started = time.monotonic()
    prefix = "sudo -n incus --project raft"
    aliases = json.loads(remote(host, prefix + " image list --format json"))
    if any(a["name"] == alias for image in aliases for a in image["aliases"]):
        raise RuntimeError(alias + " exists; choose a fresh alias or review its removal explicitly")
    images = json.loads(
        remote(host, prefix + f" image list images:debian/13/{architecture} --format json")
    )
    bases = [
        image
        for image in images
        if image["type"] == image_type
        and image["properties"].get("variant") == "default"
        and image["properties"].get("architecture") == architecture
    ]
    if len(bases) != 1:
        raise RuntimeError(f"Expected exactly one native Debian 13 default {image_type} image")
    fingerprint = bases[0]["fingerprint"]
    # Incus --project selects the source project; the destination must be explicit.
    remote(host, prefix + " image copy images:" + fingerprint + " local: --target-project raft")
    print(f"Published {image_type} base fingerprint: {fingerprint}; builder: {builder}", flush=True)
    remote(
        host,
        prefix + f" launch {fingerprint} {builder}{vm_flag} -c limits.cpu=2 -c limits.memory=4GiB",
    )
    if vm:
        # Incus reports Running before the guest agent can accept exec or file requests.
        deadline = time.monotonic() + 120
        while True:
            try:
                remote(
                    host,
                    prefix + f" exec {builder} -- true",
                    timeout=max(0, deadline - time.monotonic()),
                )
                break
            except RuntimeError as error:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(
                        f"Incus agent did not become ready in {builder}: {error}"
                    ) from error
                time.sleep(min(2, remaining))
    # Stage outside /tmp: its boot-time tmpfs mount can hide an early file push.
    staged = remote(host, "mktemp -d /tmp/raft-build.XXXXXXXX").strip()
    if not re.fullmatch(r"/tmp/raft-build\.[a-zA-Z0-9]{8}", staged):
        raise RuntimeError("Host returned an invalid image build staging path")
    try:
        for source, guest, mode in [
            ("images/incus/build.sh", "/root/raft-build.sh", "755"),
            ("images/incus/install-voxl.sh", "/root/raft-install-voxl.sh", "755"),
            ("images/incus/AGENTS.md", "/root/raft-AGENTS.md", "644"),
            ("images/incus/desktop.sh", "/usr/local/bin/raft-desktop", "755"),
            ("images/incus/desktop-novnc.sh", "/usr/local/bin/raft-desktop-novnc", "755"),
            (
                "images/incus/raft-desktop.service",
                "/etc/systemd/system/raft-desktop.service",
                "644",
            ),
            (
                "images/incus/raft-desktop-voxl.service",
                "/etc/systemd/system/raft-desktop-voxl.service",
                "644",
            ),
            (
                "images/incus/raft-desktop-novnc.service",
                "/etc/systemd/system/raft-desktop-novnc.service",
                "644",
            ),
        ]:
            path = f"{staged}/{Path(guest).name}"
            copy(host, ROOT / source, path)
            remote(host, prefix + f" file push {path} {builder}{guest} --mode {mode}")
    finally:
        remote(host, f"rm -f -- {staged}/* && rmdir -- {staged}")
    remote(host, prefix + f" exec {builder} -- bash /root/raft-build.sh")
    remote(
        host,
        prefix
        + f" exec {builder} -- rm /root/raft-build.sh /root/raft-install-voxl.sh /root/raft-AGENTS.md",
    )
    remote(host, prefix + f" stop {builder} --timeout 30")
    print(
        remote(
            host,
            prefix
            + f" publish {builder} --alias "
            + shlex.quote(alias)
            + " --compression gzip description="
            + shlex.quote(f"Raft Debian 13 {architecture} development workspace"),
        )
    )
    # Build failures intentionally retain their named builder for diagnostics.
    # A successful immutable publication no longer needs its writable builder.
    remote(host, prefix + f" delete {builder}")
    published = json.loads(remote(host, prefix + " image list " + alias + " --format json"))
    fingerprint = next(
        image["fingerprint"]
        for image in published
        if any(item["name"] == alias for item in image["aliases"])
    )
    prepare_image_cache(host, fingerprint, image_type=image_type)
    print(
        f"Native {architecture} image built in {time.monotonic() - started:.1f} seconds", flush=True
    )
    return fingerprint


def main():
    configured = hosts()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--location", choices=configured, required=True)
    parser.add_argument(
        "--alias", default="raft-dev", help="New image alias; existing aliases are refused"
    )
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", args.alias):
        parser.error("alias must use letters, digits, underscores or hyphens")
    build(configured[args.location], args.alias)


if __name__ == "__main__":
    main()
