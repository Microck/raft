# Raft Proxmox VM plugin

This optional plugin and registration wrapper are separate from Raft and need
Python 3.11+, an OpenSSH client, and Raft 0.9.1+. Each box is a full QEMU clone of
one Linux template on one Proxmox VE node. You do not install Incus on Proxmox.
No additional Python packages or plugin daemon are needed.

## Prepare a dedicated template and pool

- Create a dedicated, flat Proxmox resource pool for Raft workspaces. Keep the
  template outside the pool. Provide a Linux QEMU template with a cloud-init disk,
  DHCP on a controller-reachable IPv4 network, OpenSSH with an Ed25519 host key,
  and QEMU Guest Agent installed, running, and enabled in the VM settings.
  Disable automatic boot, high availability, custom cloud-init data and
  unattended jobs on the template. Clean cloud-init state and remove old SSH
  host keys before templating so each clone generates its own keys.
- Set up a non-root cloud-init user that can access and write to `/workspace`
  (create the directory in the template). This preview assumes the base guest
  and Proxmox administrators are trusted. Use an isolated guest network and
  enforce any egress and resource limits in Proxmox; Raft's Incus policies do
  not apply. Do not expose guest SSH publicly.
- Give a dedicated privilege-separated API token only the necessary permissions:
  read and clone the one template; audit and allocate VMs in the target pool;
  configure cloud-init, CPU and memory and manage power for pool VMs; read guest
  agent interfaces and files for pool VMs; allocate disks on the target
  datastore and use the template's bridge. Match the user's and token's effective
  permissions. On PVE versions with granular agent roles, use
  `VM.GuestAgent.Audit` and `VM.GuestAgent.FileRead`. Guest-agent file-read can read
  guest files; do not grant it on unrelated VMs. Consult the
  [PVE API viewer](https://pve.proxmox.com/pve-docs/api-viewer/) for release-specific
  permissions; do not use a root or cluster-wide administrator token.
- Set an Ed25519 client keypair dedicated to the plugin, with the public key in
  a neighboring `.pub` file. SSH is noninteractive, with the configured identity
  and no SSH agent; provision the private key accordingly. Install the trusted
  PVE CA on the controller, or point `ca_file` to its PEM certificate. Never
  disable TLS verification.

## Install, check and register

From a Raft checkout, `pipx install ./examples/proxmox` installs the optional
`raft-proxmox` wrapper without changing Raft. Alternatively, run
`python3 /absolute/path/raft_proxmox.py` in place of `raft-proxmox`
below; the script has no package dependencies.


Put a copy of [config.example.json](config.example.json) somewhere private and
edit it. Use a new random `owner_id` for each location (generate one with
`python3 -c 'import uuid; print(uuid.uuid4())'`) and keep it stable.
Paths for the CA and identity are relative to the config. Omit `storage` to
clone onto the source storage, or omit `ca_file` if system TLS trust suffices.
Set `RAFT_PROXMOX_TOKEN_SECRET` from your local secret store in the shell that
runs Raft. Do not put it in config or pass it as a CLI argument.

```sh
raft-proxmox --config /absolute/path/pve.json --manual-lifecycle check
raft-proxmox --config /absolute/path/pve.json --manual-lifecycle register pve
raft plugin info pve
box=$(raft new --location pve --persistent --purpose "Build smoke test")
raft exec "$box" -- printf '%s\n' 'literal $HOME'
raft list --location pve
raft stop "$box"
raft resume "$box" --ttl 600
raft destroy "$box"
```

`check` only reads the pool and template. `register` runs `raft plugin add`
with absolute paths to the Python interpreter, script and config; registration
itself does not contact Proxmox. Keep those files at their registered paths.
Removing a Raft plugin registration never deletes VMs.

## Preview limits and failure handling

- **No automatic expiry.** VMs must be stopped or destroyed explicitly. The
  wrapper requires a manual-lifecycle acknowledgement. The protocol supplies
  a 600-second default, and Raft requires `--ttl` for `resume`; only the
  default/placeholder `600` is accepted and a warning is printed on both
  commands. `--disposable`, custom TTL values, disk overrides, snapshots, `run`,
  detached exec, backups and forwarding are not implemented. Remove any
  nondefault controller TTL or disk-size defaults for this location before use.
- `stop` and `destroy` use a graceful guest shutdown, with no force-stop. A
  VM must still match its pool, node, VMID and ownership marker before deletion.
  Keep the pool dedicated; do not rename, move or edit metadata on managed VMs.
- If provisioning fails or a PVE task outcome is uncertain, the plugin does
  not blindly retry or delete. It prints the candidate VMID and handle to stderr.
  Inspect the task in PVE and use `raft list --location pve` to find owned VMs.
  Clean up owned VMs explicitly before trying again.
- SSH requires exactly one guest IPv4 address in `guest_cidr`. The plugin
  reads the host public key via the guest agent over authenticated TLS and
  pins it for the SSH invocation. It does not accept an unverified SSH key,
  read the controller's SSH configuration, or fall back to a public tunnel.

Local test suite (starts a disposable HTTPS fake API; no real VM or API token):

```sh
python3 -m unittest discover -s examples/proxmox -v
```
