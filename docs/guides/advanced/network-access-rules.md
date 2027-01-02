# Advanced: Network access rules

This guide explains which services and networks are accessible from each VLAN on your PrivateBox.

---

## Quick reference

These rules describe routed IPv4 traffic in the Nano trial. Return traffic is allowed for established
connections. Devices on the same VLAN can usually communicate through the switch or access point
without reaching OPNsense. Enable client isolation on that equipment if peers must be separated.

| Client network | Internet | Other networks |
| --- | --- | --- |
| Trusted, untagged | Allowed | Management, IoT and cameras. Guest is blocked. |
| Guest, VLAN 30 | Allowed | DNS and gateway time only |
| IoT Cloud, VLAN 40 | Allowed | DNS and gateway time. Can reply to Trusted. |
| IoT Local, VLAN 50 | Blocked | DNS and gateway time. Can reply to Trusted. |
| Cameras Cloud, VLAN 60 | Allowed | DNS and gateway time. Can reply to Trusted. |
| Cameras Local, VLAN 70 | Blocked | DNS and gateway time. Can reply to Trusted. |

Services (VLAN 20) is reserved for infrastructure. Keep ordinary clients off it.
The LAN port carries tagged traffic as well as Trusted. Use a managed switch or VLAN-aware access point
to assign client networks and prevent clients from selecting infrastructure VLANs.

## Access from trusted network (Default LAN)

Use the [six HTTPS management names](../../../README.md#after-installation) with the
[verified Caddy root](../getting-started/certificate-trust.md). Open `https://proxmox.lan` for the hypervisor.
During a trial the host return route can prevent direct connections to `10.10.20.20:8006`.

## NVR and camera recording

Place a trusted recorder on the untagged network. Configure it to initiate connections to cameras.
A camera cannot initiate a connection to a recorder on Trusted under the default policy.
A device on the same camera VLAN can reach peers unless the switch or access point blocks it.

## DNS filtering

DHCP advertises AdGuard Home at `10.10.20.10`. Clients can query it on TCP and UDP port 53.
Each client gateway provides time service on UDP port 123. Even local-only devices can resolve external
names through AdGuard. DNS queries may therefore reach external resolvers. Clients with internet
access may use a resolver of their own. Verify filtering with the [DNS checks](../getting-started/troubleshooting-guide.md#when-dns-stops).

## Network isolation benefits

The default rules limit connections between client networks and restrict management access.
Test from each network you use. Keep the upstream isolated from household systems and keep
the Proxmox management interface off public networks.
