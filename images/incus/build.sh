#!/bin/bash
# Run inside a fresh native ARM64 or AMD64 Debian 13 Incus image, without host secrets.
set -eu
case "$(dpkg --print-architecture)" in
  arm64) node_arch=arm64 ;;
  amd64) node_arch=x64 ;;
  *) echo 'Raft images support ARM64 and AMD64' >&2; exit 1 ;;
esac
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y --no-install-recommends apparmor ca-certificates curl git git-lfs openssh-server rsync jq ripgrep fd-find sqlite3 imagemagick tmux hyperfine file less sudo locales python3 python3-pip python3-venv pipx build-essential clang cmake ninja-build golang rustc cargo default-jdk maven gradle kotlin scala ruby ruby-bundler php-cli composer erlang-base elixir r-base docker.io docker-cli docker-buildx chromium chromium-sandbox ffmpeg unzip xz-utils tar x11vnc xvfb x11-utils novnc websockify openbox dbus-x11
# Debian's gh is years behind, so use GitHub's own package source.
install -d -m 755 /etc/apt/keyrings
curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg -o /etc/apt/keyrings/githubcli-archive-keyring.gpg
chmod 644 /etc/apt/keyrings/githubcli-archive-keyring.gpg
printf 'deb [arch=%s signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main\n' "$(dpkg --print-architecture)" > /etc/apt/sources.list.d/github-cli.list
# That source may supply gh and nothing else, in this build and in later guest installs.
cat > /etc/apt/preferences.d/github-cli <<'PIN'
Package: *
Pin: origin cli.github.com
Pin-Priority: -1

Package: gh
Pin: origin cli.github.com
Pin-Priority: 500
PIN
apt-get update -qq
apt-get install -y --no-install-recommends gh
# Debian renames fd to fdfind; projects and agents expect fd.
ln -s /usr/bin/fdfind /usr/local/bin/fd
# Ubuntu hosts restrict unprofiled user namespaces. Load a guest-local rule
# for Chromium's exact executable so its sandbox can create its namespaces.
# Incus's outer confinement and the host-wide restriction remain in force.
cat > /etc/apparmor.d/raft-chromium <<'PROFILE'
abi <abi/4.0>,
include <tunables/global>
profile raft-chromium /usr/lib/chromium/chromium flags=(unconfined) {
  userns,
}
PROFILE
systemctl enable apparmor
systemctl restart apparmor
mkdir -p /workspace /opt/raft
node_archive="node-v24.21.0-linux-${node_arch}.tar.xz"
curl -fsSL -A 'OpenAI File Downloader, XaiImageApiFetch/1.0' "https://nodejs.org/dist/v24.21.0/${node_archive}" -o /tmp/raft-node.tar.xz
curl -fsSL -A 'OpenAI File Downloader, XaiImageApiFetch/1.0' https://nodejs.org/dist/v24.21.0/SHASUMS256.txt -o /tmp/raft-node.sha256
cd /tmp
awk -v archive="$node_archive" '$2 == archive {print $1 "  raft-node.tar.xz"}' raft-node.sha256 | sha256sum -c -
tar -xJf /tmp/raft-node.tar.xz -C /usr/local --strip-components=1
PIPX_HOME=/opt/raft/pipx PIPX_BIN_DIR=/usr/local/bin pipx install uv==0.12.23
npm install -g pnpm@12.9.1 bun@1.4.2 deno@2.9.6
bash /root/raft-install-voxl.sh
curl -fsSL -A 'OpenAI File Downloader, XaiImageApiFetch/1.0' https://dot.net/v1/dotnet-install.sh -o /tmp/raft-dotnet-install.sh
bash /tmp/raft-dotnet-install.sh --version 10.0.401 --install-dir /usr/local/share/dotnet
ln -s /usr/local/share/dotnet/dotnet /usr/local/bin/dotnet
# Load the box guide into agents installed later. Claude Code reads its managed
# memory file. Codex has no system-wide AGENTS.md, so its system config gets a copy;
# a user's own developer_instructions in ~/.codex/config.toml replaces that copy.
install -m 644 /root/raft-AGENTS.md /opt/raft/AGENTS.md
mkdir -p /etc/claude-code /etc/codex
ln -s /opt/raft/AGENTS.md /etc/claude-code/CLAUDE.md
python3 - <<'GUIDE'
import json
from pathlib import Path
guide = Path("/opt/raft/AGENTS.md").read_text()
Path("/etc/codex/config.toml").write_text(f"developer_instructions = {json.dumps(guide)}\n")
GUIDE
useradd -m -s /bin/bash developer
install -d -o developer -g developer /workspace/Downloads
printf 'developer ALL=(ALL) NOPASSWD:ALL\n' > /etc/sudoers.d/raft-developer
chmod 440 /etc/sudoers.d/raft-developer
mkdir -p /etc/ssh/sshd_config.d /etc/systemd/system/ssh.service.d
printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin prohibit-password\nHostKey /etc/ssh/ssh_host_ed25519_key\n' > /etc/ssh/sshd_config.d/00-raft.conf
# Generate keys before sshd validates them; published templates contain no host keys.
# Only the advertised Ed25519 key is needed; generating unused RSA keys slows first boot.
cat > /etc/systemd/system/ssh.service.d/raft-keys.conf <<'UNIT'
[Service]
ExecStartPre=
ExecStartPre=/bin/sh -ec 'test -f /etc/ssh/ssh_host_ed25519_key || ssh-keygen -q -t ed25519 -N "" -f /etc/ssh/ssh_host_ed25519_key'
ExecStartPre=/usr/sbin/sshd -t
UNIT
systemctl daemon-reload
systemctl enable docker ssh
systemctl start docker
docker info --format '{{.ServerVersion}}'
dpkg-query -W > /opt/raft/packages.tsv
npm list -g --depth=0 --json > /opt/raft/npm-packages.json
apt-get clean
rm -rf /var/lib/apt/lists/* /tmp/raft-node* /tmp/raft-dotnet-install.sh /root/.npm/_cacache /root/.npm/_logs
rm -f /etc/ssh/ssh_host_*
truncate -s 0 /etc/machine-id
