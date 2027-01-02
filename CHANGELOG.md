# Changelog

## Unreleased

- The [v0.1 trial candidate](docs/releases/v0.1-preview.md) selects the updated Nano installer and native Kea DHCP. Host preparation checks all seven IPv4 subnets for overlap, both VM disks and the LAN link. Keep the spare port unplugged during provisioning.
- Service images and Caddy build inputs now use the tested versions. New installations omit the legacy cutover and optional third-VM jobs from Semaphore.
- The DNS check queries both resolvers directly over TCP and UDP and treats missing answers as failures.

- AdGuard Home now runs with a small init process to clean up HTTPS health check helpers. This prevents process exhaustion during extended uptime. Applying a changed AdGuard Quadlet restarts the container and briefly interrupts DNS.

### Nano installer for new Proxmox VE 9 hosts

- Each `.lan` service has its own certificate name, so browsers that trust the local Caddy authority accept all six addresses. `opnsense.lan` now goes through Caddy like the others, and its login form works there.
- Portainer creates its admin account when it first starts. Earlier installers skipped this step and left Portainer locked.
- Rerunning the AdGuard deployment replaces outdated PrivateBox DNS answers and keeps your own.
- New firewalls retain local logs across restarts and collect aggregate health graphs. Log rotation keeps up to 30 files per category with a 10 MiB rotation threshold. Temporary files stay in RAM.
- Quickstart now previews changes with `--dry-run`, requires confirmation or `--yes` and checks for occupied guest IDs before installation.
- `--local` uses the checkout's committed HEAD for both bootstrap and Semaphore. Uncommitted files stay on the host.
- The firewall uses the signed OPNsense 26.7 Nano image. Each installation generates its own console password, Trusted SSH key and privileged API credential. See [management and recovery](docs/architecture/deployment-automation/bootstrap-flow.md#phase-2-opnsense-deployment).
- Debian provisioning transfers private setup files over SSH. Semaphore uses SQLite and a read-only copy of the playbooks selected by the installer. Existing installations retain their repository and database settings.
- Host repository changes are opt-in. Confirm that APT works before installation, including the Ceph sources.

A nested installation with local snapshots passed ten Semaphore tasks and a cold boot. Physical network cutover and browser certificate trust were outside that test. Use a fresh host for installation. This installer does not upgrade existing VMs.
