"""Offline checks for Nano XML and credential handoff. No external service required."""

import base64
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from bootstrap.lib import opnsense_nano as nano

FACTORY = b"""<opnsense><trigger_initial_wizard/><system>
<use_mfs_tmp/><use_mfs_var/><hostname>factory</hostname><primaryconsole>serial</primaryconsole><serialspeed>115200</serialspeed>
<user><name>root</name><password>factory</password></user><ssh><group>admins</group></ssh>
<webgui><protocol>https</protocol></webgui></system>
<interfaces><wan><if>mismatch1</if><ipaddr>dhcp</ipaddr><ipaddrv6>dhcp6</ipaddrv6><dhcp6-ia-pd-len>56</dhcp6-ia-pd-len></wan>
<lan><if>mismatch0</if></lan></interfaces><dnsmasq/><OPNsense><Firewall><Filter><rules>
<rule><enabled>1</enabled><quick>1</quick><interface>lan</interface>
<direction>in</direction><protocol>any</protocol><destination_net>any</destination_net></rule>
<rule><description>factory allow all</description></rule>
</rules></Filter></Firewall></OPNsense></opnsense>"""


class NanoTests(unittest.TestCase):
    def setUp(self):
        self.xml = nano.seed(FACTORY, "new-hash", "ssh-ed25519 first")
        self.root = ET.fromstring(self.xml)
        self.rules = self.root.findall("OPNsense/Firewall/Filter/rules/rule")

    def test_persistent_logging_and_health_survive_handoff(self):
        final = ET.fromstring(nano.handoff(self.xml, "ssh-ed25519 second"))
        for tree in (self.root, final):
            self.assertIsNone(tree.find("system/use_mfs_var"))
            self.assertIsNotNone(tree.find("system/use_mfs_tmp"))
            logs = tree.find("OPNsense/Syslog")
            self.assertEqual(logs.get("version"), "1.0.2")
            self.assertEqual({e.tag: e.text for e in logs.find("general")}, {
                "enabled": "1", "loglocal": "1", "maxpreserve": "30", "maxfilesize": "10",
            })
            health = tree.find("OPNsense/SystemHealth")
            self.assertEqual(health.get("version"), "1.0.0")
            self.assertEqual(health.findtext("enabled"), "1")
            self.assertIsNone(tree.find("OPNsense/Netflow"))
            self.assertIsNone(tree.find("dnsmasq/log_queries"))

    def test_refuse_unexpected_reporting_models(self):
        for changed in (FACTORY.replace(b"<use_mfs_var/>", b""),
                        FACTORY.replace(b"<use_mfs_tmp/>", b""),
                        FACTORY.replace(b"<OPNsense>", b"<OPNsense><Syslog/>"),
                        FACTORY.replace(b"<OPNsense>", b"<OPNsense><SystemHealth/>"),
                        FACTORY.replace(b"<OPNsense>", b"<rrd/><OPNsense>")):
            with self.assertRaisesRegex(nano.Failure, "logging or reporting"):
                nano.seed(changed, "new-hash", "ssh-ed25519 first")

    def test_refuse_volatile_or_unidentified_log_storage(self):
        for result in ("1\n2", "", "error\nerror"):
            console = unittest.mock.Mock()
            console.run.return_value = result
            with self.assertRaisesRegex(nano.Failure, "persistent root"):
                nano.verify_console(console, final=True)

    def test_ipv4_only_network_policy(self):
        self.assertIsNone(self.root.find("interfaces/wan/ipaddrv6"))
        self.assertIsNone(self.root.find("interfaces/wan/dhcp6-ia-pd-len"))
        self.assertTrue(all(rule.findtext("ipprotocol") == "inet" for rule in self.rules))

    def test_device_assignments(self):
        self.assertEqual(self.root.findtext("interfaces/wan/if"), "vtnet0")
        self.assertEqual(self.root.findtext("interfaces/lan/if"), "vtnet1")
        self.assertEqual(self.root.findtext("interfaces/lan/ipaddr"), "10.10.10.1")
        vlans = self.root.findall("vlans/vlan")
        self.assertEqual(len(vlans), 6)
        for i, vlan in enumerate(vlans, start=1):
            tag = (i+1)*10
            self.assertEqual(vlan.findtext("tag"), str(tag))
            self.assertEqual(vlan.findtext("if"), "vtnet1")
            iface = self.root.find(f"interfaces/opt{i}")
            self.assertEqual(iface.findtext("if"), vlan.findtext("vlanif"))
            self.assertEqual(iface.findtext("ipaddr"), f"10.10.{tag}.1")
        self.assertEqual(self.root.findtext("interfaces/opt1/if"), nano.VLAN)

    def test_only_resolver_is_seeded(self):
        # DHCP is configured after the update. The factory dnsmasq server must stay off.
        self.assertEqual({e.tag: e.text for e in self.root.find("dnsmasq")}, {"enable": "0"})
        self.assertEqual(self.root.findtext("OPNsense/unboundplus/general/active_interface"), "lan,opt1")

    def test_dhcp_uses_native_kea_settings(self):
        saved, status = [], {"kea": "running", "dnsmasq": "disabled"}

        def fake(path, payload=None):
            if path.endswith("search_subnet"):
                return {"rows": list(saved)}
            if path.endswith("add_subnet"):
                saved.append(payload["subnet4"])
                return {"result": "saved"}
            if path.endswith("dhcpv4/set"):
                self.general = payload["dhcpv4"]["general"]
                return {"result": "saved"}
            if path.endswith("reconfigure"):
                return {"status": "ok"}
            return {"status": status[path.split("/")[0]]}

        with patch.object(nano, "api", fake), patch.object(nano.time, "sleep"):
            nano.configure_dhcp()
            self.assertEqual(self.general["interfaces"], "lan,opt2,opt3,opt4,opt5,opt6")
            self.assertEqual([s["pools"] for s in saved], [
                "10.10.10.100-10.10.10.200", "10.10.30.100-10.10.30.120", "10.10.40.100-10.10.40.200",
                "10.10.50.100-10.10.50.200", "10.10.60.100-10.10.60.150", "10.10.70.100-10.10.70.150"])
            for net in saved:
                self.assertEqual(net["ping_check"], "1")
                self.assertEqual(net["option_data"], {"routers": f"10.10.{net['subnet_id']}.1",
                                                      "domain_name_servers": "10.10.20.10"})
            # Existing subnets, a second server and a stopped service are all errors.
            with self.assertRaises(nano.Failure):
                nano.configure_dhcp()
            for name, value in (("dnsmasq", "running"), ("kea", "stopped")):
                saved.clear()
                with self.subTest(name), patch.dict(status, {name: value}), self.assertRaises(nano.Failure):
                    nano.configure_dhcp()

    def test_dns_is_encrypted_and_ready_for_failover(self):
        calls = []

        def fake(path, payload=None, plain=False):
            calls.append((path, payload))
            if path.endswith("search_dot") and any(p.endswith("add_dot") for p, _ in calls):
                rows = [dict(c["dot"], port="53" if plain else c["dot"]["port"])
                        for p, c in calls if p.endswith("add_dot")]
                return {"rows": rows}
            if "/search_" in path:
                return {"rows": []}
            return {"result": "saved"} if payload else {"status": "OK\n\n" if "d_nat" in path else "ok"}

        with patch.object(nano, "api", fake):
            nano.configure_dns()
        sent = {}
        for path, payload in calls:
            if payload:
                sent.setdefault(path.rsplit("/", 1)[1], []).extend(payload.values())
        # The add_forward endpoint stores unencrypted forwarders.
        self.assertNotIn("add_forward", sent)
        self.assertEqual({(d["server"], d["port"], d["verify"]) for d in sent["add_dot"]},
                         {("9.9.9.9", "853", "dns.quad9.net"), ("149.112.112.112", "853", "dns.quad9.net")})
        self.assertEqual(len(sent["add_host_override"]), 6)
        filtering = sent["add_dnsbl"][0]["source_nets"].split(",")
        self.assertEqual(len(filtering), 6)
        self.assertNotIn("10.10.20.0/24", filtering)
        redirect = sent["add_rule"][0]
        self.assertEqual(redirect["destination"], {"network": nano.FAILOVER_ALIAS, "port": "53"})
        self.assertEqual((redirect["target"], redirect["local-port"], redirect["pass"]), (nano.GATEWAY, "53", "pass"))
        self.assertNotIn("opt1", redirect["interface"].split(","))
        self.assertEqual(sent["add_item"][0]["type"], "external")

        calls.clear()
        with patch.object(nano, "api", lambda p, b=None: fake(p, b, plain=True)), \
                self.assertRaisesRegex(nano.Failure, "Encrypted DNS"):
            nano.configure_dns()
        with patch.object(nano, "api", lambda p, b=None: {"rows": [{"uuid": "x"}]}), \
                self.assertRaisesRegex(nano.Failure, "existing entries"):
            nano.configure_dns()

    def test_ssh_policy_in_either_case(self):
        good = "PubkeyAuthentication yes\nPasswordAuthentication no\nKbdInteractiveAuthentication no"
        # An accepted policy continues to the listener check, which fails on this fixture.
        for policy, message in ((good, "listeners"), (good.lower(), "listeners"), ("", "Unsafe SSH"),
                                (good.replace("PasswordAuthentication no", "PasswordAuthentication yes"), "Unsafe SSH"),
                                (good.replace("KbdInteractiveAuthentication no", ""), "Unsafe SSH")):
            replies = {"stat": "1\n1", "ifconfig vtnet1": "inet 10.10.10.1 netmask 0xffffff00",
                       "ifconfig vlan00": "inet 10.10.20.1 netmask 0xffffff00 vlan: 20 parent interface: vtnet1",
                       "pfctl -si": "Status: Enabled", "pfctl -sr": "0", "/usr/local/sbin/sshd": policy, "sockstat": ""}
            console = unittest.mock.Mock()
            console.run.side_effect = lambda cmd: next(v for k, v in replies.items() if cmd.startswith(k))
            with self.subTest(policy=policy), self.assertRaisesRegex(nano.Failure, message):
                nano.verify_console(console, final=True)

    def test_pinned_update(self):
        good = {"opnsense-version": "OPNsense 26.7.11p3 (amd64)", "opnsense-update -S": "98765432",
                "cat /usr/local/opnsense/version/base": "26.7.11\n26.7.11", "rm -f": "",
                "grep PRIVATEBOX_UPDATE": "PRIVATEBOX_UPDATE 0", "grep url:": 'url: "https://x/${ABI}/26.7/latest",'}

        class FakeConsole:
            def __init__(self, **changes):
                self.replies, self.commands = dict(good, **changes), []

            def run(self, cmd):
                self.commands.append(cmd)
                return next(v for k, v in self.replies.items() if cmd.startswith(k))

        with patch.object(nano.time, "sleep"):
            console = FakeConsole()
            nano.update(console, "26.7.11")
            job = next(c for c in console.commands if "daemon" in c)
            self.assertIn("-n 26.7/MINT/26.7.11/latest && opnsense-update -bkp -r 26.7.11;", job)
            self.assertIn("opnsense-update -sd", job)
            for key, value in (("opnsense-update -S", ""), ("grep PRIVATEBOX_UPDATE", "PRIVATEBOX_UPDATE 1"),
                               ("opnsense-version", "OPNsense 26.7 (amd64)"),
                               ("opnsense-version", "OPNsense 26.7.110 (amd64)"),
                               ("cat /usr/local/opnsense/version/base", "26.7.11\n26.7"),
                               ("grep url:", "https://x/26.7/MINT/26.7.11/latest")):
                with self.subTest(key=key, value=value), self.assertRaises(nano.Failure):
                    nano.update(FakeConsole(**{key: value}), "26.7.11")
            with self.assertRaises(nano.Failure):
                nano.update(FakeConsole(), "26.7.11; reboot")

    def test_network_separation(self):
        self.assertNotIn(b"factory allow all", self.xml)
        self.assertFalse(any(r.findtext("interface") == "wan" for r in self.rules))
        for idx in range(2, 7):
            rules = [r for r in self.rules if r.findtext("interface") == f"opt{idx}"]
            self.assertTrue(all(r.findtext("quick") == "1" for r in rules))
            if idx in (4, 6):
                self.assertFalse(any(r.findtext("destination_net") == "any" for r in rules))
            else:
                self.assertEqual(rules[-1].findtext("destination_net"), "any")
                self.assertIn("10.0.0.0/8", [r.findtext("destination_net") for r in rules
                                           if r.findtext("action") == "block"])

    def test_handoff_preserves_live_settings(self):
        ET.SubElement(self.root, "cert").text = "runtime-identity"
        self.rules[0].find("protocol").text = "TCP"
        final = ET.fromstring(nano.handoff(ET.tostring(self.root), "ssh-ed25519 second"))
        for tree, interface, source, key in [(self.root, "opt1", nano.HOST, "first"),
                                              (final, "lan", nano.TRUSTED, "second")]:
            self.assertIsNone(tree.find("system/ssh/passwordauth"))
            self.assertEqual(tree.findtext("system/ssh/interfaces"), interface)
            self.assertEqual(tree.findtext("system/user/password"), "new-hash")
            auth = base64.b64decode(tree.findtext("system/user/authorizedkeys")).decode()
            self.assertEqual(auth, f'from="{source}",restrict ssh-ed25519 {key}\n')
            allow = [r for r in tree.findall("OPNsense/Firewall/Filter/rules/rule")
                     if r.findtext("destination_port") == "22" and r.findtext("action") == "pass"]
            self.assertEqual(len(allow), 1)
            self.assertEqual(allow[0].findtext("source_net"), source)
            self.assertEqual(allow[0].findtext("interface"), interface)
        self.assertEqual(final.findtext("cert"), "runtime-identity")

    def test_refuse_changed_policy(self):
        for changed in (self.xml.replace(b"bootstrap SSH", b"unknown"),
                        self.xml.replace(b">10.10.20.20<", b">any<"),
                        self.xml.replace(b"</ssh>", b"<passwordauth/></ssh>")):
            with self.assertRaises(nano.Failure):
                nano.handoff(changed, "new-key")

    def test_iso_mismatch_stops_before_import(self):
        class FakeConsole:
            def __init__(self):
                self.commands = []

            def run(self, cmd):
                self.commands.append(cmd)
                for prefix, value in (("opnsense-version", "OPNsense 26.7 (amd64)"),
                                      ("ls ", "/dev/cd0"), ("mktemp", "/tmp/privatebox.abcd1234"),
                                      ("mount_", "MOUNTED"), ("umount", "CLEAN")):
                    if cmd.startswith(prefix):
                        return value
                return hashlib.sha256(b"wrong").hexdigest()

        console = FakeConsole()
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "seed/conf/config.xml"
            path.parent.mkdir(parents=True)
            path.write_bytes(self.xml)
            with self.assertRaises(nano.Failure):
                nano.import_seed(console, Path(work))
        self.assertTrue(console.commands[-1].startswith("umount"))
        self.assertFalse(any(cmd.startswith("opnsense-importer") for cmd in console.commands))

    def test_pinned_api_auth_is_never_an_argument(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(nano, "STATE", Path(folder)):
            (nano.STATE / "api.json").write_text('{"key":"sample","secret":"canary"}')
            (nano.STATE / "api.pin").write_text("sha256//fixture")
            with patch.object(nano, "command", return_value=b'{"status":"ok"}') as client:
                nano.api_check()
            self.assertIn("--pinnedpubkey", client.call_args.args)
            auth = base64.b64encode(b"sample:canary")
            self.assertIn(auth, client.call_args.kwargs["data"])
            self.assertNotIn(auth.decode(), str(client.call_args.args))
