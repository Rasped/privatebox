# PrivateBox installer

Start with the [Quickstart instructions](../README.md#quick-start) on a fresh Proxmox VE 9 host.
The wrapper checks guest IDs, asks for approval and fetches the pinned installer.
Running `bootstrap.sh` directly without `--dry-run` starts provisioning immediately.

1. `prepare-host.sh` checks storage, prepares networking and generates credentials.
2. `deploy-opnsense.sh` verifies and provisions an OPNsense Nano image.
3. `create-vm.sh` provisions Debian 13 and transfers private setup files over SSH.
4. `setup-guest.sh` installs Semaphore, stages the pinned playbooks and starts service deployment.

Treat the Proxmox log at `/tmp/privatebox-bootstrap.log` and the guest log at
`/var/log/privatebox-guest-setup.log` as private. Follow the [recovery guide](../docs/architecture/deployment-automation/bootstrap-flow.md#recovering-a-guest-installation)
after an interruption. Preserve the existing guests and credentials.

## Local checkouts

To transfer a committed revision without copying your Git credentials, create a bundle on the
development machine. Run the following in a trusted, full checkout with the desired commit checked out.
The bundle includes reachable history, so keep it private.

```sh
umask 077
git rev-parse HEAD
git bundle create ../privatebox.bundle HEAD
```

Copy `../privatebox.bundle` over SSH to a fresh Proxmox host. As root, use a new directory and compare the
commit ID with the one above before running Quickstart.

```sh
git clone privatebox.bundle privatebox
cd privatebox
git rev-parse HEAD
bash quickstart.sh --local --dry-run
bash quickstart.sh --local
```

The script you invoke runs directly, so review the wrapper itself. It checks out the selected commit
in a private temporary directory. The SSH setup transfer contains a Git pack with the commit and
its tracked files. The guest verifies the objects and sets the local `main` branch to the selected commit.
An invalid pack stops setup. The normal read-only Semaphore mounts and service jobs stay the same.
Later commits on either machine do not update the installed repository.

## Checking a release

Keep the playbook commit, the installer commit that pins it in `setup-guest.sh`, and the Quickstart
commit that pins the installer in that order. Preserve all three commits when merging.
Run these checks in a full checkout from the repository root with Bash 5, Git, Python 3, curl and GNU timeout.

```sh
bash bootstrap/validate-files.sh
python3 -m unittest discover -s tests
python3 tools/check-release.py
```

Run `python3 -m unittest discover -s tests/integration` for the service image, trial job, AdGuard and Caddy checks. These require PyYAML, Jinja, Ansible and Caddy 2.

To test custom-domain Referer handling separately, run `python3 tests/integration/test_caddy_ddns.py`
with PyYAML, Ansible and Caddy 2 installed. This renders the DDNS template and exercises its OPNsense header rule
on loopback. It does not contact a DNS provider, request certificates or log in to a firewall.

For a private candidate, sign in with GitHub CLI on the development machine and run
`python3 tools/check-release.py --published "$(git rev-parse HEAD)" --authenticated`.
This mode compares the wrapper from the GitHub contents API and uses the CLI as a Git credential helper
for this check only. It leaves access on the Proxmox host and guest unchanged.

To verify anonymous access, run `python3 tools/check-release.py --published "$(git rev-parse HEAD)"`.
Repeat with `--published main` after promotion. The check compares the raw wrapper with local HEAD,
fetches both commits into temporary directories and clones the local Semaphore source with network access
disabled for that clone. It skips host provisioning, ownership changes and service startup.
A complete install test requires a separate fresh Proxmox host.
