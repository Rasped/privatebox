# Try PrivateBox alongside your router

Start with one test computer on a separate IPv4 network. Leave your existing router, DHCP, DNS and Wi-Fi running.
Quickstart configures the Proxmox host and two guests. It does not move household devices to PrivateBox.

## 1. Prerequisites

- A dedicated dual-NIC system with at least 8 GB RAM and [space for both VMs and staging](../../../README.md#system-requirements).
- A fresh Proxmox VE 9.x installation on Debian 13 (Trixie), free guest IDs 100 and 9000, a local console and backups.
- An isolated upstream network with internet access, DHCP for OPNsense WAN and room for both the host and guest MAC addresses.
  Use an isolated lab router or a dedicated, filtered segment that prevents access to household devices and protects Proxmox.
  Quickstart does not install a guard for a shared upstream. Keep the host off the public internet.
- Upstream addresses outside the seven PrivateBox /24 networks (`10.10.10.0/24`, `10.10.20.0/24` and so on through `10.10.70.0/24`).
- Working APT repositories. As root, check that `apt-get --error-on=any update` succeeds.
  For HTTP 401 on an unsubscribed node, check both PVE and Ceph enterprise sources in **Repositories**.
  Disable inaccessible feeds and enable the appropriate PVE no-subscription repository on a standalone node without Ceph.
  The optional [repository helper](../../architecture/deployment-automation/bootstrap-flow.md) changes only the PVE channel.

## 2. Identify the ports

```mermaid
flowchart LR
    Upstream[Isolated upstream] --> WAN[vmbr0 - Proxmox and firewall WAN]
    WAN --> Firewall[OPNsense]
    Firewall --> LAN[vmbr1 - Trusted]
    LAN --> Client[One test computer after installation]
```

1. Record the gateway, DNS and DHCP server on a household device so you can check them later.
2. Connect only the upstream port. Identify it at the Proxmox console using `ip -4 route`, `ip -br link` and `bridge link`.
   Confirm the default route uses the upstream bridge (normally `vmbr0`). Verify the physical jacks by link state.
3. Leave the spare Ethernet port unplugged during installation. It will belong to `vmbr1`.
   Never connect this port to the household LAN, switch or mesh.

## 3. Install on Proxmox

Run as root on the host. For a trusted Git checkout use the [local instructions](../../../README.md#install-from-a-local-checkout)
and skip the download steps below. Run Quickstart only once.
For GitHub downloads, both the host and Debian guest need internet access to GitHub.

```bash
curl -fsSL https://raw.githubusercontent.com/Rasped/privatebox/main/quickstart.sh -o quickstart.sh
bash quickstart.sh --help
```

Inspect the script. Check that help shows `--yes` and a default bootstrap commit before using the preview.
Older wrappers could modify the host during a dry run.

```bash
bash quickstart.sh --dry-run
```

The preview shows the default route and the LAN selection policy. Host preparation later checks subnet overlap and the selected port. Verify the physical jacks yourself.
Replace `nic1` with your verified spare port, then run the installer and confirm the prompt.

```bash
PRIVATEBOX_LAN_NIC=nic1 bash quickstart.sh
```

### Save credentials for either installation method

Avoid creating other guests until installation finishes. Save the management credentials privately.
Quickstart displays them on the terminal or prints the path to a root-only file.
Use the services password with `admin` for Semaphore and Portainer. Proxmox keeps its existing login.
[Firewall credentials](../../architecture/deployment-automation/bootstrap-flow.md#phase-2-opnsense-deployment)
are separate and stored in `/etc/privatebox/opnsense/` on Proxmox.
Optional: to avoid the browser warning, [export the certificate](certificate-trust.md#1-export-the-public-root) before switching networks.

## 4. Test one client

1. On Proxmox, check `qm list`, `qm config 100`, `qm config 9000` and `bridge link`.
   Expect both guests running, firewall `net0` on the upstream bridge, firewall `net1` on `vmbr1`
   and VM 9000 on `vmbr1` with tag 20. Check the spare port belongs only to `vmbr1`. Stop if the mapping differs.
2. On the test computer, turn off Wi-Fi, bridging and internet sharing. Connect it directly to the spare port.
   Use untagged Ethernet with automatic address and DNS settings.
3. Expect an address from `10.10.10.100` through `10.10.10.200`, gateway `10.10.10.1` and DNS `10.10.20.10`.
   Run `nslookup privatebox.lan` and expect `10.10.20.10`. Check internet access and verify household settings stayed unchanged.
4. Expect a [certificate warning](certificate-trust.md) the first time you open each page.
   Open `https://privatebox.lan` for the dashboard and `https://proxmox.lan` for Proxmox.
   [All six names](../../../README.md#after-installation) use Caddy. Direct `10.10.20.20:8006` can time out
   because Proxmox still sends replies through its upstream gateway. Keep the host default route in place.

## 5. End the trial

Disconnect the test computer and return it to its original network. Renew its lease and verify the original gateway and DNS.
[Remove any temporary CA trust](certificate-trust.md#remove-trust). Shut down the guests and host cleanly from the console when finished.
Disconnecting the cables leaves the installed disks and host configuration intact.
For a missing dashboard or failed DNS lookup, see [recovery checks](troubleshooting-guide.md#when-dns-stops).

If household settings change unexpectedly or you lose control of the test network, disconnect both PrivateBox cables immediately.
Keep the existing router running, renew affected clients and verify the recorded settings before troubleshooting at the console.

Stop here for a trial. Leave the Go Live job unused. Replacing a router requires a separate [cutover plan](router-configuration.md).
