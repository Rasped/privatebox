# PrivateBox

[![License: EUPL-1.2](https://img.shields.io/badge/License-EUPL--1.2-blue.svg)](https://joinup.ec.europa.eu/collection/eupl/eupl-text-eupl-12)
[![PRs Welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)](CONTRIBUTING.md)

PrivateBox uses shell scripts, Python, and Ansible to turn a bare-metal Proxmox server into an open-source firewall and network manager.

> **Note:** PrivateBox was originally designed as a commercial hardware appliance. Due to rising RAM and SSD prices making the target hardware unviable, the project has pivoted to a free and open-source software project. Bring your own hardware, run the scripts, and you're set.

---

### Architecture overview

PrivateBox runs two core virtual machines on a single Proxmox host. The Management VM, in turn, runs all the containerized services.

```mermaid
graph TD
    subgraph Proxmox VE Host
        A(OPNsense VM);
        subgraph Management VM
            direction TB
            D[AdGuard Home];
            E[Homer Dashboard];
            G[Semaphore];
            H[Portainer];
        end
    end
```

### Network layout

Two bridges, VLAN isolation, all services on a dedicated management network:

| Bridge | Role | Subnet |
| :--- | :--- | :--- |
| `vmbr0` | WAN (ISP uplink) | DHCP from ISP |
| `vmbr1` | LAN (VLAN-aware) | `10.10.10.0/24` (trusted), `10.10.20.0/24` (services), + guest/IoT/camera VLANs |

OPNsense routes between VLANs. All management services bind to `10.10.20.10` and are only accessible from the trusted network.

## Key features

-   **OPNsense® Firewall**: Deploys and configures a full OPNsense® VM for routing and security.
-   **Network-Wide DNS Filtering**: Deploys AdGuard Home for blocking ads and trackers on all devices.
-   **Fully Automated**: A single script orchestrates the entire deployment on a fresh Proxmox host.
-   **Web-Based Management**: Includes Portainer and Semaphore for easy management of your stack.
-   **Optional TLS Certificates**: Includes a playbook to automatically acquire Let's Encrypt certificates for a custom domain.

## System requirements

-   **Hardware**: A dual-NIC system with at least 8 GB RAM. Allow for a 16 GiB firewall disk, a 10 GiB management disk, at least 5 GiB free in `/var/tmp` and space for the Debian image cache.
-   **Software**: Proxmox VE 9.x on Debian 13 (Trixie) with [working APT sources](docs/guides/getting-started/getting-started.md#1-prerequisites).
-   **Network**: A stable internet connection for the initial installation.

## Quick start

### Install from a local checkout

> **Private release candidate.** Keep credentials, backups and guest disks private.

On a fresh Proxmox host with Git installed, run these commands from the root of a trusted
PrivateBox checkout that includes `--local`. Review the printed commit before approving.

```bash
bash quickstart.sh --local --dry-run
bash quickstart.sh --local
```

The wrapper runs as root. It warns about uncommitted changes and uses the committed `HEAD`
for both bootstrap and Semaphore. Commit any installer or playbook edits you want included.
The host sends the snapshot to the management VM over SSH. Neither machine needs GitHub
credentials for PrivateBox. Package and image downloads still require internet access.
See [local checkout details](bootstrap/README.md#local-checkouts) for transfer and verification.

### Download Quickstart from GitHub

> **Private candidate.** The commands below require anonymous GitHub access. While the repository is private,
> the Quickstart URL returns HTTP 404. Copying the wrapper to Proxmox is insufficient because both Proxmox
> and the new Debian guest fetch their own commits. Wait for the public download check to pass before installing.

Use a fresh Proxmox VE host. As root, download and inspect the installer.

```bash
curl -fsSL https://raw.githubusercontent.com/Rasped/privatebox/main/quickstart.sh -o quickstart.sh
bash quickstart.sh --help
```

Check that help lists `--yes` and a default bootstrap commit before using `--dry-run`.
Older wrappers could change host settings and delete VM 9000 during a dry run.
With the updated wrapper, preview the plan first. Run the second command when ready to approve the installation.

```bash
bash quickstart.sh --dry-run
bash quickstart.sh
```

The Nano installer checks that guest IDs 100 (firewall) and 9000 (management) are free.
Quickstart selects a fixed Nano installer revision. That installer downloads the matching playbooks and makes them available to Semaphore from a read-only local repository.
The checks do not reserve IDs. Avoid creating other guests until installation finishes.
If Git is missing, quickstart installs it after approval using the host's configured APT sources.
The subsequent bootstrap changes host networking, package configuration and credentials.

---

## After installation

Bootstrap displays management credentials on a terminal or reports their private file location.
Nano generates separate firewall credentials on Proxmox under `/etc/privatebox/opnsense/`.
Store the `console` password and `trusted` operator key securely. See the [Nano deployment guide](docs/architecture/deployment-automation/bootstrap-flow.md#phase-2-opnsense-deployment).

| Service | Purpose | Access |
| :--- | :--- | :--- |
| **OPNsense®** | Firewall / Router (VM) | `https://10.10.20.1` |
| **AdGuard Home** | DNS Filtering & Ad-Blocking | `https://10.10.20.10:3443` |
| **Semaphore** | Ansible Automation UI | `https://10.10.20.10:2443` |
| **Portainer** | Container Management UI | `https://10.10.20.10:1443` |
| **Homer Dashboard** | Service Dashboard | `http://10.10.20.10:8081` |

These addresses are on the Services VLAN (`10.10.20.0/24`). Your devices need to be on the Trusted LAN (`10.10.10.0/24`) — OPNsense routes between them. A directly connected Trusted client can use untagged Ethernet. Extending tagged networks requires VLAN-capable equipment. See the [network access rules](docs/guides/advanced/network-access-rules.md) and [VLAN guide](docs/guides/advanced/how-to-use-vlans.md) for details.

Once you point your network's DNS to `10.10.20.10`, the `.lan` domains also work (e.g. `https://adguard.lan`, `https://portainer.lan`).

<details>
<summary><b>View deployment process & advanced options</b></summary>

### Deployment architecture

After confirmation, quickstart downloads the selected bootstrap revision and starts four phases.

1. Prepare the host, network bridges, credentials and automation tokens.
2. Verify the signed OPNsense Nano image, provision the firewall offline, then verify key-only SSH and the firewall API.
3. Provision the Debian 13 management VM with cloud-init.
4. Start Podman and Semaphore in the guest, then run service jobs and verify installation.

### Installation arguments

The default bootstrap revision is a pinned Git commit. Quickstart prints the resolved commit and logs it when `logger` is available.
Use only one of `--local`, `--commit`, `--tag` or `--branch`. The chosen code runs as root. With a remote revision, the selected installer defines the playbook pin. With `--local`, both use the same local commit.

```bash
bash quickstart.sh --dry-run       # Local checks only. Skips Git downloads and bootstrap.
bash quickstart.sh --yes           # Required for unattended installation. Keeps all host checks.
bash quickstart.sh --no-cleanup    # Retain this run's private checkout.
bash quickstart.sh --verbose       # Show detailed bootstrap output.
bash quickstart.sh --branch main   # Follow the development branch explicitly.
bash quickstart.sh --commit d83edc4ef7d3bbc4dfb54a0a2f43630043558b4c
```

Use `--tag NAME` only with a full PrivateBox release tag.
For unattended SSH runs, pass `--yes` explicitly. To review the prompt interactively, allocate a terminal with `ssh -t`.

</details>

---

## Contributing

Contributions are welcome. Please review [CONTRIBUTING.md](CONTRIBUTING.md) for our code of conduct and pull request process.

## License

This project is licensed under the EUPL-1.2. See the [LICENSE](LICENSE) file for details.

---

## Known issues

### Intel i226-V power management bug

If your hardware uses Intel i226-V network controllers (common in Intel N100/N150/N200/N305 systems), **do not run `powertop --auto-tune`** or enable ASPM power management features. There is a confirmed bug in the Linux kernel `igc` driver that causes system freezes and network failures when power management is enabled on these controllers.

**Reference:** [Linux Kernel Bugzilla #218499](https://bugzilla.kernel.org/show_bug.cgi?id=218499)

**Workarounds:**
- Never use `powertop --auto-tune` on i226-V systems
- Disable ASPM in BIOS if experiencing network issues
- Add `pcie_aspm=off` to kernel boot parameters if needed

This issue does not affect normal PrivateBox operation.
