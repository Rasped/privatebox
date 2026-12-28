#!/bin/bash
# Runs only inside the clean nested PVE guest, never on the physical host.
set -euo pipefail
umask 077
[[ $(hostname -s) == pbxlab && $(systemd-detect-virt) == kvm && $PWD == /root/test-src ]]
[[ ! -e /etc/pve/ceph.conf && ! -e /etc/pve/corosync.conf ]]
echo "Playbook snapshot $(cat playbooks.commit)"
apt_api=/nodes/pbxlab/apt/repositories
digest=$(pvesh get "$apt_api" --output-format json | python3 -c '
import json, sys
data = json.load(sys.stdin)
repos = next(f["repositories"] for f in data["files"]
             if f["path"] == "/etc/apt/sources.list.d/ceph.sources")
if (len(repos) != 1 or repos[0]["Components"] != ["enterprise"] or
        repos[0]["URIs"] != ["https://enterprise.proxmox.com/debian/ceph-tentacle"]):
    sys.exit("Unexpected Ceph repository")
print(data["digest"])')
pvesh create "$apt_api" --path /etc/apt/sources.list.d/ceph.sources --index 0 --enabled 0 --digest "$digest"
bash bootstrap/proxmox-optimize.sh --apply --no-subscription > /root/lab-apt.log 2>&1
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends git > /root/git-install.log 2>&1
git init -q -b main
git add -- quickstart.sh bootstrap ansible/files/opnsense/create-apikey.php
git -c user.name="PrivateBox Test" -c user.email=lab@example.invalid commit -qm "Lab installer"
revision=$(git rev-parse HEAD)
echo "Running Quickstart with installer $revision"
export GIT_ALLOW_PROTOCOL=file GIT_CONFIG_COUNT=1
export GIT_CONFIG_KEY_0=url.file:///root/test-src.insteadOf
export GIT_CONFIG_VALUE_0=https://github.com/Rasped/privatebox
# Keep the full log on the guest. Stream only known milestones over SSH.
bash quickstart.sh --yes --commit "$revision" 2>&1 | tee /root/bootstrap-test.log |
    while IFS= read -r line; do
        case "$line" in
            "Phase "[1-4]": "*|"Verifying installation") printf '%s\n' "$line" ;;
            "Verified signed OPNsense "*|"Booting offline "*|"Checking provisioned console"*|"Checking authenticated Services"*|"Verifying Trusted SSH"*|"Creating firewall API"*|"OPNsense deployment failed:"*) printf '%s\n' "$line" ;;
            "  Building Semaphore "*) echo "Building Semaphore" ;;
            "  Generating service templates"|"  Running service orchestration") echo "${line#  }" ;;
        esac
    done
