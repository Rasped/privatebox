---
status: implemented
implemented_in: v1.0.0
category: core
complexity: high
dependencies:
  - ansible
  - semaphore
maintenance_priority: high
last_updated: 2026-12-27
---

# PrivateBox Bootstrap Execution Flow

This document maps out the complete order of script execution during PrivateBox bootstrap.

## Overview

The bootstrap process consists of 4 phases, starting from a workstation and culminating in a fully deployed management VM with services.

**Key Points:**
- **Generate Templates is called TWICE:** once before orchestration, once during (step 6/8)
- **8-step orchestration** deploys all services in dependency order
- **Portainer** is deployed first, before other services
- **Caddy** is deployed last as reverse proxy for .lan domain access
- **All 8 playbooks** are deployed automatically (7 Ansible playbooks + 1 Python script called twice)

---

## Execution flow

### Installer entry point

Run [quickstart.sh](../../../quickstart.sh) as root on the Proxmox host.

1. Validate arguments, Proxmox VE 9.x, Debian Trixie, dependencies and cluster guest IDs.
2. Print the plan. A dry run ends here, before any installation steps.
3. Request confirmation or require `--yes` for unattended use. Acquire a host-local lock.
4. Install Git if missing using existing APT sources. Fetch the selected revision in a new private directory.
5. Record the resolved commit, recheck guest IDs and invoke `bootstrap/bootstrap.sh`.
6. Preserve the bootstrap exit status and clean up this checkout unless `--no-cleanup` was supplied.

---

### Main orchestrator on the Proxmox host

The [orchestrator](../../../bootstrap/bootstrap.sh) manages four phases. Quickstart selects this installer by full commit ID.
The installer pins its corresponding playbook commit in `setup-guest.sh`. See [release checks](../../../bootstrap/README.md#checking-a-release).

Run the following checks from the repository root on the Proxmox host.

```bash
bash bootstrap/bootstrap.sh --help
bash bootstrap/bootstrap.sh --dry-run
```

The preview validates required inputs, command availability, timeout settings and guest ID availability.
It exits before acquiring a lock, creating files, generating credentials or invoking phase scripts.
Direct execution without `--dry-run` begins provisioning immediately. It assumes the supported host described in the
[quickstart requirements](../../../README.md#system-requirements).
Do not run competing provisioning jobs. The ID checks cannot reserve resources across the cluster.

#### Recovering a guest installation

Once both VM creation scripts succeed, bootstrap stores a root-only checkpoint in `/var/lib/privatebox/bootstrap/guest.conf`.
It contains the management address, VM IDs, username and generated passwords. Protect it as a credential file.
If monitoring or verification fails, resolve the reported problem on the existing VMs and run the same revision again.

```bash
bash bootstrap/bootstrap.sh --resume --dry-run
bash bootstrap/bootstrap.sh --resume
```

Resume checks that the saved VMs are running, then monitors the existing guest and repeats verification.
It does not rerun cloud-init, restart failed services or recreate either VM. A guest marker ending in `ERROR` still fails.
Failures before the checkpoint require inspecting the provisioned resources first. Bootstrap does not attempt automatic rollback.
If a hard shutdown leaves `/tmp/privatebox-config.conf`, inspect it privately and confirm no install is active before moving it aside.

| Setting | Default | Scope |
| --- | --- | --- |
| `PRIVATEBOX_GUEST_TIMEOUT` | 1500 seconds | SSH readiness and guest completion together |
| `PRIVATEBOX_VERIFY_TIMEOUT` | 180 seconds | The complete verification subprocess |

Interactive runs print the two generated passwords on the terminal after verification.
For redirected output, bootstrap prints the path to a root-only `credentials.*` file in `/var/lib/privatebox/bootstrap/`.
It also saves this file if provisioning fails after loading valid credentials and before writing the checkpoint.
Transfer the passwords to secure storage and remove the credentials file when finished.
The checkpoint is removed after successful verification and credential delivery.

---

#### Phase 1: host preparation

The revised [prepare-host.sh](../../../bootstrap/prepare-host.sh) runs on the Proxmox host.
To inspect storage, network interfaces and account availability without running installation phases, use its own preview from the repository root.

```bash
bash bootstrap/prepare-host.sh --dry-run
```

The wrapper and orchestrator have separate previews. Neither calls this phase during a dry run.
Use the orchestrator for installation. Running host preparation by itself creates credentials and leaves a configuration file for the next phase.

- Use Proxmox VE 9.x on Debian 13 Trixie. Keep 26 GiB available on active `local-lvm` image storage and 5 GiB free in `/var/tmp`.
  The checks use available space. They do not reserve storage or guest IDs.
- The default IPv4 route must use a WAN bridge distinct from `vmbr1`. The LAN needs one available physical Ethernet port.
  If several qualify, set `PRIVATEBOX_LAN_NIC` to the intended interface name for preview and installation.
- An existing `vmbr1` must be VLAN-aware with a physical port. The services interface `vmbr1.20` uses `10.10.20.20/24`.
  Preparation preserves conflicting configurations and stops. It validates proposed changes with `ifquery` and backs up the interfaces file.
  On failure it attempts to restore its changes unless the file has been independently edited.
- The host needs working APT sources for missing packages. The [repository optimizer](#optional-proxmox-repository-setup)
  is skipped by default. It runs before dependency installation when requested.
- Preparation requires a free `automation@pve` account name. It creates a privilege-separated token with explicit ACLs.
  The guest connects to the Proxmox API at `10.10.20.20`. A pre-existing account or token is never rotated by this phase.
- The next VM script copies the host's Ed25519 key into the guest. Host preparation refuses unrelated key pairs.
  Existing authorized keys are preserved. The host TLS key and configuration file are restricted to root.

The orchestrator reserves `/tmp/privatebox-config.conf` before invoking this phase and removes it when it exits.
If a later phase fails before the guest checkpoint exists, inspect the account, keys and network configuration before retrying.
Installed packages, newly created SSH keys and certificates can remain after an interrupted run.

#### Optional Proxmox repository setup

The revised [optimizer](../../../bootstrap/proxmox-optimize.sh) delegates to a [Python helper](../../../bootstrap/lib/pve_repositories.py).
It supports Proxmox VE 9.x on Debian 13 Trixie. Run it from the revised checkout as root on the host.
Running the script without arguments performs a read-only inspection. Cluster nodes are limited to inspection.

```bash
# Inspect the current PVE channel
bash bootstrap/proxmox-optimize.sh

# Preview a switch without modifying sources
bash bootstrap/proxmox-optimize.sh --dry-run --no-subscription
```

Choose the command that matches the intended channel. Neither command installs or upgrades packages.

| Standalone command | Host preparation setting | Effect |
| --- | --- | --- |
| Skip the script | `PRIVATEBOX_OPTIMIZE_HOST=0` (default) | Keep the regular dependency installation flow |
| `bash bootstrap/proxmox-optimize.sh --apply` | `PRIVATEBOX_OPTIMIZE_HOST=1` | Refresh APT with the current PVE channel |
| `bash bootstrap/proxmox-optimize.sh --apply --no-subscription` | `PRIVATEBOX_OPTIMIZE_HOST=no-subscription` | Switch PVE channel and refresh APT |

Use the [Proxmox repository guidance](https://github.com/proxmox/pve-docs/blob/master/pve-package-repos.adoc) when selecting a channel.
Proxmox recommends the enterprise repository for production. The no-subscription channel is intended for testing and non-production use.
Host preparation's `--dry-run` previews the selected mode. A standalone optimizer run is useful before quickstart if Git needs installing.

The optimizer uses the node's [repository API](https://github.com/proxmox/pve-manager/blob/master/PVE/API2/APT.pm#L528-L815).
It targets individual PVE entries, protects custom and combined stanzas, and leaves Debian, Ceph and third-party sources alone.
Review inaccessible Ceph enterprise sources separately. A failure from any source during the refresh fails the operation.

On failure, the helper attempts to reverse verified channel changes. A newly added repository remains disabled after rollback.
If another administrator edited the sources or a write cannot be verified, inspect the node's **Repositories** panel before retrying.
APT caches and successful switches are outside the later network rollback.

The optimizer leaves HA, Corosync and the web interface unchanged. It warns if an older `no-nag-script` hook exists.
It does not remove existing hooks or undo modifications from earlier releases.

---

#### Phase 2: OPNsense deployment

After host preparation, bootstrap runs [deploy-opnsense.sh](../../../bootstrap/deploy-opnsense.sh) on the Proxmox node.
To check the prerequisites separately, run the following command as root on the prepared host.

```bash
bash bootstrap/deploy-opnsense.sh --dry-run
```

The preview checks the platform, VM ID, bridges, address, storage and dependencies without creating a VM.

1. Proxmox downloads the 26.7 Nano compressed image, detached signature and release public key into `/var/tmp/privatebox-nano/`. The installer pins all three SHA-256 digests and verifies the signature of the uncompressed image with OpenSSL. For offline use prepopulate that directory with the three root-owned files (mode 0600) named in `deploy-opnsense.sh`.
2. The installer imports the raw disk directly to the selected ID, defaults to 100, expands the disk to 16 GiB and starts with both VirtIO NICs unbridged and down. No template VM is created. Standalone `OPNSENSE_START=false` stops after disk staging. Keep that guest isolated because the factory configuration is still active.
3. The [Nano helper](../../../bootstrap/lib/opnsense_nano.py) reads factory XML from a read-only UFS2 mount in a private mount namespace. It generates per-install credentials, sets up Trusted and VLANs 20–70 and builds a temporary Rock Ridge ISO in Proxmox local ISO storage. The serial console verifies the disc and active configuration against the seed before the ISO is detached and deleted.
4. An offline cold boot checks the configured NICs, packet filter, management listeners, effective SSH policy and SSH host key. The next boot connects only the LAN. Source-restricted SSH from Proxmox at `10.10.20.20` checks the peer MAC and pinned host identity. It creates the API credential, pins the HTTPS public key, and changes the live configuration to allow SSH from Trusted only.
5. The next boot connects WAN. The installer updates OPNsense from the signed 26.7 image to the release pinned as `UPDATE` in `deploy-opnsense.sh`, using that release's package snapshot and signed base and kernel sets. It then restores the default update repository, so later updates follow the normal release channel.
6. After another reboot the installer checks the installed release and the handoff, and removes the temporary private key. It configures DHCP over the authenticated API. The Services gateway, the API and DHCP must work before autostart and `/var/log/privatebox/opnsense-100.deployed` are enabled. The Nano Semaphore jobs verify the API, register its secrets and check the resolver without copying the operator key.

**LAN activation and IPv4 leases.** When creating `vmbr1`, host preparation brings up its Ethernet port with the bridge and checks the administrative UP flag.
Keep the selected Ethernet port unplugged until installation completes. A live bridge must have only the
selected port, administratively up. Host preparation checks IPv4 subnet overlap, and deployment checks
physical carrier again before configuring Kea. These checks cannot detect a cable attached after installation.

Kea serves DHCPv4 on the six client networks. Services uses static addresses only. The settings are OPNsense's own, under **Services → Kea DHCP**,
so they are part of the firewall backup and can be changed there. Each subnet has ping check enabled: Kea
pings an address before offering it and skips it if something replies. This needs OPNsense 26.7.5 or later.

**Firewall logs and health graphs.** New installations keep OPNsense logs on the VM disk across reboots.
Temporary files in `/tmp` stay in RAM. Under **System → Settings → Logging**, local rotation keeps
30 files per log category and rotates files above 10 MiB. This targets about 30 days at daily rotation.
Busy logs can cover fewer days. Rotation runs periodically, so the threshold is not a disk quota.
Protect the VM disk and its backups because logs may include network addresses and device activity.

**Reporting → Health** shows aggregate system and interface history after the first collection cycles.
The installer enables the RRD collector and leaves DNS query reporting and NetFlow off.
These defaults apply to fresh installations. Existing firewalls keep their settings.

**Management and recovery.** Keep `/etc/privatebox/opnsense/` on Proxmox private. The `console` file contains the independent root password for console and HTTPS login. The `trusted` private key allows privileged noninteractive SSH commands from Trusted to `10.10.10.1`. Copy it only over a secure channel to a protected operator account. Use the accompanying `known_hosts` file with `HostKeyAlias=privatebox-fw` and strict checking. The API credential in `api.json` is privileged. Treat the Semaphore environment as sensitive. After an intentional firewall certificate change, verify its new public key independently before updating `api.pin`.

**If deployment fails**, inspect the Proxmox task history, the guest and `/var/log/privatebox/opnsense-100-deployment.log`. Substitute your selected VM ID. Keep any incomplete guest isolated. Review attached media and the credential directory before retrying. An interrupted import can leave a private seed ISO behind. The installer never destroys a guest automatically. The `--resume` checkpoint is only available after management VM provisioning.

---

#### Phase 3: management VM provisioning

Bootstrap runs [create-vm.sh](../../../bootstrap/create-vm.sh) on Proxmox after the firewall passes its checks.
With the host preparation file still available, preview this step separately with the following command.

```bash
bash bootstrap/create-vm.sh --dry-run
```

The preview checks the platform, guest ID, storage, network, key pair, certificate and scripts. It skips downloads and VM changes.
The deployment uses the following sequence.

1. Check the SHA-512 digest of Debian 13 genericcloud amd64 build `20261217-2695`.
   To provision from cache, place `debian-13-genericcloud-amd64-20261217-2695.qcow2` in `/var/lib/vz/template/cache/`.
   The older unversioned filename works if its contents match the same digest. Otherwise the installer fetches the dated image.
2. Recheck ID 9000, import the disk through Proxmox and configure VLAN 20, `10.10.20.10/24` and gateway `10.10.20.1`.
   Cloud-init receives the network settings and public SSH key. The pinned image supplies the default `debian` account.
   Setting `--ciuser` on Proxmox VE 9.3.1 generates a deprecated `user` field that makes cloud-init 25.1.4 return status 2.
3. Use the first SSH host key seen during provisioning and reject changes for the rest of the handoff.
   Check the guest UUID and MAC address against VM 9000, then wait for cloud-init to finish.
   Use an isolated, trusted services network during first boot. The identity checks help catch an address conflict.
4. Transfer the guest configuration, scripts, TLS pair and a dedicated Semaphore SSH key over SSH.
   The Proxmox host's private SSH key stays on the host. The guest TLS key is readable by UID 1001, which runs Semaphore, and root.
   The installer enables password login for the Debian administrator after installing the generated password.
5. Enable VM autostart after the firewall. Authorize the new Semaphore key for root SSH from `10.10.20.10` only.
   The key allows terminal allocation for Ansible and disables SSH forwarding.
   Start `privatebox-setup.service` in the guest. The orchestrator now saves the monitoring checkpoint.

**If provisioning fails**, check `/tmp/privatebox-bootstrap.log`, the VM console and the Proxmox task history.
An interrupted transfer may leave private files in `/run/privatebox-incoming` on the guest. Inspect them as root.
If abandoning the VM, revoke the corresponding `privatebox-semaphore-<VM UUID>` entry in `/root/.ssh/authorized_keys` on Proxmox.
Preserve unrelated entries. The installer leaves existing and partially provisioned VMs in place.
If the guest job already started, check `journalctl -u privatebox-setup.service` and the guest progress marker before retrying.

---

#### Phase 4: Guest setup

On the new Debian VM, `privatebox-setup.service` runs [setup-guest.sh](../../../bootstrap/setup-guest.sh) once as root.
Before the first run, `sudo bash /usr/local/bin/setup-guest.sh --dry-run` checks the staged inputs without changing the guest.
Normal bootstrap starts the job automatically.

1. Validate the private configuration, SSH key, TLS file permissions and API library. Check for an existing installation.
2. Update Debian packages, install Podman and the QEMU guest agent, and check that the certificate matches the private key.
3. Start the guest agent and enable the local Podman socket for Portainer. Build `localhost/semaphore-proxmox:2.20.26-1` from the pinned
   Semaphore image and the verified proxmoxer wheel. The image build checks the Python imports and Ansible.
4. Fetch the pinned playbook commit into a bare Git repository. Verify the commit before running Semaphore setup in an isolated container. Pass the administrator password through standard input.
   Check the resulting SQLite database and encryption settings before installing the configuration.
5. Start `semaphore.service` through the Quadlet in `/etc/containers/systemd/semaphore.container`.
   The service uses the local image on reboot. This installer creates no nightly rebuild timer.
6. Wait up to two minutes for HTTPS on port 2443 using the guest certificate. Call `create_default_projects`
   and confirm the Proxmox key upload and HTTPS availability before reporting success.

The initial build and playbook fetch need network access. The Quadlet mounts `/opt/semaphore/playbooks.git`
and `/opt/semaphore/playbooks.gitconfig` read-only. Inside the container, Git maps the PrivateBox repository URL
`https://privatebox.invalid/playbooks.git` to `file:///playbooks.git`. The reserved hostname prevents a missing
mapping from silently selecting a public branch. The local `main` branch stays at the verified commit.
If a job tries to resolve that hostname, check the two mounts and the Git configuration.
Back up the Git configuration and repository along with the Semaphore state. Existing installations keep their original
repository settings. Jobs that download other dependencies can still require network access.

**If setup fails**, check these locations on the management VM.

```bash
sudo tail -n 60 /var/log/privatebox-guest-setup.log
sudo journalctl -u privatebox-setup.service -u semaphore.service -n 60
sudo tail -n 10 /etc/privatebox-install-complete
```

Treat logs as private. Preserve `/opt/semaphore/data/` and `/opt/semaphore/config/` together.
The database contains scheduled tasks and encrypted credentials. The matching configuration contains the keys needed to read them.
The installer refuses existing state, including legacy BoltDB deployments and rebuild timers.
It does not migrate a database or restart an interrupted installation. See [guest recovery](#recovering-a-guest-installation).

---

#### Phase 4 (continued): semaphore API bootstrap

**7. lib/semaphore-api.sh functions** (sourced by setup-guest.sh)
- **Location:** Installed at `/usr/local/lib/semaphore-api.sh`
- **Called by:** setup-guest.sh
- **Runs on:** Management VM
- **Purpose:** Configure Semaphore via API and deploy services

**Function Call Chain:**

```
create_default_projects()
  ├─→ wait_for_semaphore_api()
  │    └─→ Polls https://localhost:2443/api/ping
  │
  ├─→ get_admin_session()
  │    └─→ Returns session cookie for API auth
  │
  └─→ create_infrastructure_project_with_ssh_key()
       ├─→ Creates "PrivateBox" project
       ├─→ Uploads SSH keys (proxmox, container-host)
       ├─→ create_default_inventory()
       │    ├─→ Creates "localhost" inventory
       │    ├─→ Creates "container-host" inventory (VM self-management)
       │    └─→ Creates "proxmox" inventory (if API token available)
       ├─→ create_repository()
       │    └─→ Registers the local PrivateBox playbook repository
       ├─→ create_password_environment()
       │    └─→ Creates "ServicePasswords" env with ADMIN_PASSWORD, SERVICES_PASSWORD
       ├─→ create_proxmox_api_environment()
       │    └─→ Creates "ProxmoxAPI" env with token credentials (if available)
       │
       └─→ setup_template_synchronization()
            ├─→ create_api_token()
            │    └─→ Generates Semaphore API token for template-generator
            │
            ├─→ create_semaphore_api_environment()
            │    └─→ Creates "SemaphoreAPI" env with SEMAPHORE_URL, SEMAPHORE_API_TOKEN
            │
            ├─→ create_template_generator_task()
            │    └─→ Creates "Generate Templates" task → tools/generate-templates.py
            │
            ├─→ create_orchestrate_services_task()
            │    └─→ Creates "Orchestrate Services" task → tools/orchestrate-services.py
            │
            ├─→ run_generate_templates_task()
            │    ├─→ Triggers "Generate Templates" via Semaphore API
            │    │    └─→ [Semaphore runs Python script inside container]
            │    └─→ wait_for_task_completion()
            │
            └─→ run_service_orchestration()
                 ├─→ Triggers "Orchestrate Services" via Semaphore API
                 │    └─→ [Semaphore runs Python orchestrator inside container]
                 │         └─→ Calls "Generate Templates" AGAIN (step 8/12)
                 └─→ wait_for_orchestration_with_progress()
                      └─→ Streams real-time progress from Semaphore API
```

---

#### Phase 4 (continued): python orchestration

**8. tools/generate-templates.py** (via Semaphore container)
- **Location:** `tools/generate-templates.py`
- **Triggered by:** `run_generate_templates_task()` via Semaphore API
- **Runs in:** Semaphore container
- **Purpose:** Auto-generate Semaphore templates from Ansible playbooks

**Actions:**
- Scans `ansible/playbooks/**/*.yml` for playbooks
- Reads YAML front-matter metadata (vars_prompt with semaphore_* fields)
- Creates Semaphore templates via API for each playbook
- Templates include:
  - Name, description
  - Repository, inventory, environment references
  - Ansible vars_prompt converted to Semaphore survey fields

**Output:** Semaphore templates for all service playbooks

---

**9. tools/orchestrate-services.py** (via Semaphore container)
- **Location:** `tools/orchestrate-services.py`
- **Triggered by:** `run_service_orchestration()` via Semaphore API
- **Runs in:** Semaphore container
- **Purpose:** Deploy services in correct dependency order

**Execution Order (8 steps):**

1. **Portainer 1: Deploy Container Management UI**
   - Playbook: `ansible/playbooks/services/portainer-deploy.yml`
   - Purpose: Deploy Podman/Docker management UI
   - Target: Management VM (container-host)

2. **AdGuard 1: Deploy Container Service**
   - Playbook: `ansible/playbooks/services/adguard-deploy.yml`
   - Purpose: Deploy DNS filtering service
   - Target: Management VM (container-host)

3. **OPNsense 1: Configure Secure Access**
   - Playbook: `ansible/playbooks/services/opnsense-secure-access.yml`
   - Purpose: Configure secure management access to firewall
   - Target: OPNsense VM (10.10.20.1)

4. **OPNsense 2: Configure Semaphore Integration**
   - Playbook: `ansible/playbooks/services/opnsense-semaphore-integration.yml`
   - Purpose: Configure Semaphore API access to OPNsense
   - Target: OPNsense VM (10.10.20.1)

5. **OPNsense 3: Apply Post-Configuration**
   - Playbook: `ansible/playbooks/services/opnsense-post-config.yml`
   - Purpose: Verify the Services resolver on Nano or apply legacy post-configuration
   - Target: OPNsense VM (10.10.20.1)

6. **Generate Templates** (called AGAIN - 2nd time!)
   - Script: `tools/generate-templates.py`
   - Purpose: Re-scan playbooks to ensure all templates exist
   - Why: New playbooks may have been added; ensures all templates available

7. **Homer 1: Deploy Dashboard Service**
    - Playbook: `ansible/playbooks/services/homer-deploy.yml`
    - Purpose: Deploy service dashboard
    - Target: Management VM (container-host)

8. **Caddy 1: Deploy Reverse Proxy Service**
    - Playbook: `ansible/playbooks/services/caddy-deploy.yml`
    - Purpose: Deploy reverse proxy for .lan domain access
    - Target: Management VM (container-host)
    - Proxies: privatebox.lan, portainer.lan, semaphore.lan, adguard.lan, opnsense.lan, proxmox.lan
    - Ports: 80 (HTTP), 443 (HTTPS)

**Actions for each service:**
- Finds template by name via Semaphore API
- Triggers template execution (creates task)
- Polls task status until completion
- Streams progress markers back to bootstrap.sh
- Fails fast on any service deployment error

**Output:** All services running and accessible via .lan domains

**Playbook Inventory (7 total):**

**Deployed automatically (7 playbooks):**
1. portainer-deploy.yml
2. adguard-deploy.yml
3. opnsense-secure-access.yml
4. opnsense-semaphore-integration.yml
5. opnsense-post-config.yml
6. homer-deploy.yml
7. caddy-deploy.yml (final step)

**NOT deployed (manual/optional - 1 playbook):**
- `homer-update.yml` - For updating Homer config after initial deployment

---

#### Phase 4 (continued): installation verification

**10. verify-install.sh**
- **Location:** `bootstrap/verify-install.sh`
- **Called by:** bootstrap.sh Phase 4
- **Runs on:** Proxmox host
- **Purpose:** Verify successful installation and display access info

**Actions:**
- SSH into management VM
- Checks Semaphore service status
- Verifies Podman containers running
- Reads the guest completion marker and checks Semaphore project access
- Reports service health to the orchestrator

The verifier currently logs some failed health checks while returning zero.
Bootstrap checks a separate verification log for each attempt and requires the verifier's completion entry without a health failure.
If the verifier's log messages change, update this check and the [orchestration tests](../../../tests/test_bootstrap.py) together.

---

## Script execution context

| Script | Executed On | Execution Context | Triggered By |
|--------|-------------|-------------------|--------------|
| quickstart.sh | Proxmox host | Root shell | User (workstation) |
| bootstrap.sh | Proxmox host | Root shell | quickstart.sh |
| prepare-host.sh | Proxmox host | Root shell | bootstrap.sh |
| deploy-opnsense.sh | Proxmox host | Root shell | bootstrap.sh |
| create-vm.sh | Proxmox host | Root shell | bootstrap.sh |
| setup-guest.sh | Management VM | systemd service | create-vm.sh |
| lib/semaphore-api.sh | Management VM | Bash (sourced) | setup-guest.sh |
| generate-templates.py | Semaphore container | Python | Semaphore API |
| orchestrate-services.py | Semaphore container | Python | Semaphore API |
| portainer-deploy.yml | Semaphore container | Ansible | Semaphore (via orchestrator) |
| adguard-deploy.yml | Semaphore container | Ansible | Semaphore (via orchestrator) |
| opnsense-*.yml (3 playbooks) | Semaphore container | Ansible | Semaphore (via orchestrator) |
| generate-templates.py (2nd call) | Semaphore container | Python | orchestrate-services.py |
| homer-deploy.yml | Semaphore container | Ansible | Semaphore (via orchestrator) |
| caddy-deploy.yml | Semaphore container | Ansible | Semaphore (via orchestrator) |
| verify-install.sh | Proxmox host | Root shell | bootstrap.sh |

---

## Visual call tree

```
[Workstation]
    │
    └─→ quickstart.sh (on the Proxmox host via SSH)
           │
           ↓
    [Proxmox Host]
           │
           └─→ bootstrap/bootstrap.sh
                │
                ├─→ Phase 1: prepare-host.sh
                │    └─→ /tmp/privatebox-config.conf
                │
                ├─→ Phase 2: deploy-opnsense.sh
                │    └─→ VM 100 (OPNsense)
                │
                ├─→ Phase 3: create-vm.sh
                │    ├─→ VM 9000 (Debian cloud-init)
                │    ├─→ SSH transfer of guest files
                │    └─→ Starts privatebox-setup.service
                │
                ├─→ Phase 4: Guest configuration and monitoring
                │    │
                │    └─→ [Management VM - via systemd]
                │         │
                │         └─→ setup-guest.sh
                │              ├─→ System setup
                │              ├─→ Podman + Semaphore install
                │              └─→ source lib/semaphore-api.sh
                │                   │
                │                   └─→ create_default_projects()
                │                        ├─→ Create project
                │                        ├─→ Create environments
                │                        ├─→ Create repositories
                │                        ├─→ Upload SSH keys
                │                        └─→ setup_template_synchronization()
                │                             │
                │                             ├─→ create_template_generator_task()
                │                             ├─→ create_orchestrate_services_task()
                │                             │
                │                             └─→ run_generate_templates_task()
                │                                  │
                │                                  ↓
                │                            [Semaphore Container]
                │                                  │
                │                                  ├─→ tools/generate-templates.py
                │                                  │    └─→ Scans ansible/playbooks/**/*.yml
                │                                  │         └─→ Creates Semaphore templates
                │                                  │
                │                                  └─→ run_service_orchestration()
                │                                       │
                │                                       └─→ tools/orchestrate-services.py (8 steps)
                │                                            ├─→ 1. portainer-deploy.yml
                │                                            ├─→ 2. adguard-deploy.yml
                │                                            ├─→ 3. opnsense-secure-access.yml
                │                                            ├─→ 4. opnsense-semaphore-integration.yml
                │                                            ├─→ 5. opnsense-post-config.yml
                │                                            ├─→ 6. generate-templates.py (CALLED AGAIN!)
                │                                            ├─→ 7. homer-deploy.yml
                │                                            └─→ 8. caddy-deploy.yml (reverse proxy)
                │
                └─→ Phase 4 (verify): verify-install.sh
                     └─→ Display success + URLs
```

---

## Key files and their locations

### Configuration files (Generated)
- `/tmp/privatebox-config.conf` - Network and credential config (Proxmox host)
- `/etc/privatebox/config.env` - Guest settings and credentials, readable only by root
- `/etc/privatebox-install-complete` - Progress marker file (VM)
- `/etc/privatebox-proxmox-host` - Proxmox IP for inventory creation (VM)

### Guest files installed over SSH
- `/usr/local/bin/setup-guest.sh` - Phase 4 main script
- `/usr/local/lib/semaphore-api.sh` - API interaction library
- `/etc/privatebox/certs/privatebox.{crt,key}` - Self-signed HTTPS cert

### SSH Keys
- `/root/.credentials/proxmox_ssh_key` - Semaphore → Proxmox (temporary, deleted after upload)
- `/root/.credentials/semaphore_vm_key` - Semaphore → VM self-management (retained)

### Service data (Persistent)
- `/opt/semaphore/data/database.sqlite` - Semaphore database
- `/opt/semaphore/config/config.json` - Semaphore configuration and encryption keys
- `/opt/semaphore/projects` - Playbook workspace

---

## Progress markers

Throughout execution, scripts write progress markers to `/etc/privatebox-install-complete`:

```
PROGRESS:Validating guest configuration
PROGRESS:Updating Debian and installing guest packages
PROGRESS:Building Semaphore 2.20.26
PROGRESS:Initializing SQLite and the Semaphore administrator
PROGRESS:Installing the Semaphore Quadlet
PROGRESS:Starting Semaphore and checking HTTPS
PROGRESS:Configuring Semaphore projects and deploying services
PROGRESS:Creating PrivateBox project
PROGRESS:Uploading SSH keys
PROGRESS:Creating repository
PROGRESS:Creating environments
PROGRESS:Setting up template synchronization
PROGRESS:Generating service templates
PROGRESS:Running service orchestration
PROGRESS:Deploying OPNsense Post-Config
PROGRESS:Deploying AdGuard
PROGRESS:Deploying Homer
PROGRESS:All services deployed successfully
SUCCESS
```

These markers allow bootstrap.sh (Phase 4) to monitor progress in real-time.

---

## Error handling

- Each script uses `set -euo pipefail` for fail-fast behavior
- Errors write `ERROR` to `/etc/privatebox-install-complete`
- bootstrap.sh monitors for ERROR status and fails if detected
- All API operations have retry logic (typically 3 attempts)
- Service orchestration fails fast on first service deployment error

---

## Notes

- Phase 4 orchestration is the longest phase due to sequential service deployments
- 8-step orchestration with 7 Ansible playbooks + 1 Python script (called twice)
- Generate Templates is called TWICE: once before orchestration, once during (step 6)
- All steps run sequentially with fail-fast on errors
