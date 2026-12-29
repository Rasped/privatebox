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
        self.assertEqual(self.root.findtext("dnsmasq/dhcp/enable_ra"), "0")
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

    def test_dhcp_and_resolver(self):
        ranges = {n.findtext("interface"): n.findtext("end_addr")
                  for n in self.root.findall("dnsmasq/dhcp_ranges")}
        self.assertEqual(set(ranges), {"lan", "opt2", "opt3", "opt4", "opt5", "opt6"})
        self.assertEqual(ranges["opt2"], "10.10.30.120")
        self.assertEqual(self.root.findtext("dnsmasq/dhcp_options[option='6']/value"), "10.10.20.10")
        self.assertEqual(self.root.findtext("OPNsense/unboundplus/general/active_interface"), "lan,opt1")

    def test_optional_kea(self):
        seed = ET.fromstring(nano.seed(FACTORY, "new-hash", "ssh-ed25519 first", kea=True))
        self.assertEqual(seed.findtext("dnsmasq/enable"), "0")
        self.assertIsNone(seed.find("dnsmasq/dhcp_ranges"))
        with self.assertRaises(nano.Failure):
            nano.handoff(self.xml, "new-key", kea=True)
        model = ET.SubElement(ET.SubElement(seed.find("OPNsense"), "Kea"), "dhcp4", version="1.0.5")
        nano.add(model, "general", enabled="0", manual_config="0")
        final = ET.fromstring(nano.handoff(ET.tostring(seed), "new-key", kea=True))
        general = final.find("OPNsense/Kea/dhcp4/general")
        self.assertEqual(general.findtext("interfaces"), "lan,opt2,opt3,opt4,opt5,opt6")
        self.assertEqual(general.findtext("enabled"), "1")
        self.assertEqual(general.findtext("manual_config"), "1")
        cfg = nano.kea_config()["Dhcp4"]
        self.assertEqual(cfg["interfaces-config"]["interfaces"],
                         ["vtnet1", "vlan01", "vlan02", "vlan03", "vlan04", "vlan05"])
        self.assertTrue(cfg["hooks-libraries"][0]["parameters"]["enable-ping-check"])
        self.assertEqual([s["id"] for s in cfg["subnet4"]], [10, 30, 40, 50, 60, 70])
        for sub in cfg["subnet4"]:
            options = {o["name"]: o["data"] for o in sub["option-data"]}
            self.assertEqual(options["routers"], "10.10.%d.1" % sub["id"])
            self.assertEqual(options["domain-name-servers"], "10.10.20.10")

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
