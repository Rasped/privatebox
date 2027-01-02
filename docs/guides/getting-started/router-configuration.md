# Plan a router cutover

For a [side-by-side trial](getting-started.md), leave the existing gateway and its DHCP, DNS and Wi-Fi settings alone.
This checklist is for a future maintenance window. Automated cutover has not been qualified for Nano.

## Before scheduling downtime

- Verify the trial, including [certificate trust](certificate-trust.md), internet access and recovery at the physical console.
- Save the old router configuration, ISP settings, cable layout, Proxmox network configuration and DNS settings offline.
  Plan how to restore each one if management access fails. Have a separate way to get online.
- Confirm the ISP's WAN requirements. Nano starts with IPv4 DHCP. Check any PPPoE, tagging, modem or MAC requirements with the provider.
  Bridge mode on a combined modem/router can also take its Wi-Fi and routing offline.
- Plan an internal management path for Proxmox. The trial leaves a host address and default route on the upstream bridge.
  Before connecting a public uplink, verify management is reachable from inside and the host has no public-facing
  management access, including over IPv6. Keep the upstream protected until this is proven.

## Go Live job limitations

Leave [proxmox-go-live.yml](../../../ansible/playbooks/infrastructure/proxmox-go-live.yml) unused on Nano.
New trial installations omit this job from Semaphore. Older installations can still list it.
Its preflight checks SSH on `10.10.20.1:22`, which Nano closes after bootstrap.
Its address removal patterns can also match other interfaces in the same file.
Do not bypass the checks or reopen firewall SSH. If you have no tested management migration and rollback procedure,
keep the trial topology.

## Wi-Fi after a planned cutover

Use a dedicated access point or a device that supports access point mode. Follow the [manufacturer's instructions](finding-router-settings.md)
for the exact model. Configure a repurposed device offline before attaching it to the new LAN.
Ensure it has no other uplink and offers neither DHCP nor IPv6 router advertisements.
Disabling DHCP alone does not establish access point mode.

## Verify or roll back

Check a single wired client before reconnecting other devices. Confirm one expected DHCP server,
gateway `10.10.10.1`, DNS `10.10.20.10`, internet access and the [management sites](../../../README.md#after-installation).
Repeat over Wi-Fi. Check that management remains inaccessible from outside.

If any check fails, disconnect PrivateBox and the repurposed access point. Restore the previous modem, router settings
and cabling before reconnecting clients. Renew their leases and verify the original gateway, DNS and internet access.
Use the local console to restore the saved Proxmox configuration on an isolated network.
