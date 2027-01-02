# Troubleshooting the trial

## No lease or internet access

1. Check the [port mapping](getting-started.md#4-test-one-client) at the Proxmox console.
   Confirm that the test cable has carrier and both guests are running. Keep the trial LAN separate from the household switch.
2. Use a single untagged wired client with Wi-Fi and network sharing off. Renew its lease.
   Expect `10.10.10.100` through `10.10.10.200`, gateway `10.10.10.1` and DNS `10.10.20.10`.
   If several clients timed out together, retry one after boot completes and record the time for the firewall logs.
3. Check OPNsense WAN has an upstream DHCP lease and that its subnet does not overlap a PrivateBox network.
   Leave household DHCP and modem settings unchanged.

If a household device receives a trial lease, [disconnect the trial](getting-started.md#5-end-the-trial) immediately.

## Dashboard or certificate errors

From Trusted, compare the default resolver with a direct query to AdGuard.

```sh
nslookup privatebox.lan
nslookup privatebox.lan 10.10.20.10
nslookup example.org 10.10.20.10
```

- Both local queries should return `10.10.20.10`. If only the direct query works, check DHCP, VPN and browser DNS overrides.
- If direct queries time out, check VM 9000 and AdGuard at the console. Loss of the advertised resolver
  can interrupt both public and local name resolution even when routing works.
  To regain normal internet access during repairs, disconnect the client and rejoin its original network.
- If DNS works, check the client clock, use the [exact HTTPS name](../../../README.md#after-installation)
  and repeat the [certificate checks](certificate-trust.md). A raw IP address will not match a site certificate.
  A warning on the six `.lan` names is [expected](certificate-trust.md). On any other site, do not continue.

## Direct Proxmox connection times out

Use `https://proxmox.lan` from Trusted. Caddy reaches the host on the Services subnet.
At the Proxmox console, run `ip -4 route get 10.10.10.100` with the actual client address.
If replies go via the upstream gateway, direct access to `10.10.20.20:8006` can fail.
Keep the trial route unchanged. If Caddy is down, use the physical console or the original protected management path.

## A device cannot reach a service

Check the [network access rules](../advanced/network-access-rules.md) for the assigned VLAN.
For example, clients on IoT Local have no internet access, and Guest clients cannot open the dashboard.
See [VLAN setup](../advanced/how-to-use-vlans.md) for device placement.

## When DNS stops

On the Proxmox console, check the guest and the resolver separately. These checks are read-only.

```sh
qm status 100
qm status 9000
qm guest exec 9000 -- systemctl is-active adguard
qm guest exec 9000 -- podman ps --format '{{.Names}} {{.Status}}'
```

From a checkout on Proxmox or a Trusted client with Bash and `dig`, run
`bash tools/validate-dns-stack.sh`. This queries Unbound and AdGuard over TCP and UDP on port 53.
It expects the default ad filter to return 0.0.0.0 for doubleclick.net. Customized policies may differ.
A timeout or empty reply is a failure. The script does not use SSH or change your resolver.

If only AdGuard is down, use the console to inspect its service before starting it.
If VM 9000 is stopped unexpectedly, check storage and the VM task history before starting it.
On a running management VM with only AdGuard stopped, run
`qm guest exec 9000 -- systemctl start adguard.service` from Proxmox.
If the complete VM is stopped and safe to start, use `qm start 9000` instead.
Wait for the guest agent, rerun the checks and open the dashboard with the verified CA.

The firewall handles routing and DHCP separately. Existing DNS cache entries can mask an outage.
Use the original network for emergency internet access, then restore automatic DNS and renew the
wired lease after repairs. Keep the router's DNS and DHCP unchanged. Record the time to recovery.
