# Hyper-V workspaces

Register a Windows Hyper-V host as a Raft location and boot Ubuntu VMs with
`--vm`. The controller connects to Windows OpenSSH. Guest commands travel over
that SSH connection to the VM's private address on the Hyper-V Default Switch.

## Requirements

- A Linux or macOS Raft controller with Python 3.11.8 or later, OpenSSH,
  `genisoimage` and the Raft source checkout containing this example.
- A trusted Windows administrator account reachable over SSH with key
  authentication and TCP forwarding. The account manages Hyper-V, disk files
  and Scheduled Tasks. Keep the remote directory writable only by trusted
  administrators and the SSH account because expiry tasks run as SYSTEM.
- A Windows Hyper-V host with the Default Switch and enough memory and disk
  for the expected number of guests. The tested host is a Snapdragon X Elite
  Lenovo Yoga running Windows 11 Pro. The guest image matches the CPU
  architecture and boots in a Generation 2 VM with Linux guest Secure Boot.
- A verified Ubuntu cloud image. The example uses Ubuntu 24.04 ARM64. For AMD64,
  use the AMD64 cloud image.

## Prepare and register

Download the Ubuntu cloud image and verify it against the publisher's
checksums. Convert the verified image from QCOW2 to VHDX with
`qemu-img convert -f qcow2 -O vhdx IMAGE base.vhdx`. Set the template's virtual
disk size before first use. VMs use differencing disks. Keep the base image
at the same path and preserve its contents while any workspace exists.

Configure a trusted Windows SSH alias. Create a fresh `raft-hyperv` directory
in the Windows SSH user's home and copy the script and template there.

```sh
ssh yoga-windows 'powershell -NoProfile -NonInteractive -Command "New-Item -ItemType Directory -Path raft-hyperv"'
scp examples/hyperv/host.ps1 base.vhdx yoga-windows:raft-hyperv/
ssh-keygen -t ed25519 -f ~/.ssh/raft-hyperv
python3 raft.py plugin add yoga -- python3 "$PWD/examples/hyperv/plugin.py" \
    --host yoga-windows --identity "$HOME/.ssh/raft-hyperv"
```

Use a dedicated guest key and put its public key beside the private key with
the `.pub` suffix. Unattended commands need a key available without prompting.
Each guest gets a separate SSH host key through cloud-init. The controller pins
that host key even when the guest address changes. The seed drive is removed
after provisioning.

## Use

```sh
box=$(python3 raft.py new --location yoga --vm --purpose "ARM64 build")
python3 raft.py list --location yoga
python3 raft.py exec "$box" -- uname -m
python3 raft.py stop "$box"
python3 raft.py resume "$box" --ttl 600
python3 raft.py destroy "$box"
python3 raft.py run --location yoga --vm -- uname -m
```

Guests default to two CPUs and 2 GiB of RAM. Use `--cpu` and `--memory` when
creating a guest. Commands run in `/workspace` as the `raft` user with
passwordless sudo inside the VM. A persistent box keeps its disk after stop or
expiry. Disposable boxes are deleted. Windows Scheduled Tasks check deadlines once a minute while Windows is
available. If Windows is unreachable
during cancellation, the host cleanup task retains the deadline. If a
persistent creation lost its reply after finalizing, the task stops it at
expiry and the workspace remains discoverable with `raft list`.

This example supports the commands reported by `raft plugin info yoga`.
`--disk`, `--from`, detached exec, resizing on resume and `run` source or
artifact transfers are unsupported. The Windows Default Switch supplies guest
networking. Incus host policies are specific to Incus locations.

Destroy all plugin-owned boxes before removing the registration or moving the
Windows directory. Removing the registration leaves provider resources intact.
