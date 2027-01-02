"""PrivateBox Nano provisioning. Only validated, non-secret results reach stdout."""
import base64
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess as sp
import sys
import time
import uuid
import xml.etree.ElementTree as ET

STATE = Path("/etc/privatebox/opnsense")
GATEWAY = "10.10.20.1"
HOST = "10.10.20.20"
TRUSTED = "10.10.10.0/24"
VLAN = "vlan00"


class Failure(Exception):
    pass


def require(ok, message):
    if not ok:
        raise Failure(message)


def command(*args, data=b"", timeout=30):
    return sp.run(args, input=data, stdout=sp.PIPE, stderr=sp.PIPE,
                  check=True, timeout=timeout).stdout


def add(parent, name, **values):
    node = ET.SubElement(parent, name)
    for key, value in values.items():
        ET.SubElement(node, key).text = value
    return node


def array(parent, name, **values):
    node = add(parent, name, **values)
    node.set("uuid", str(uuid.uuid4()))
    return node


def authorize(user, public, source):
    line = f'from="{source}",restrict {public.strip()}\n'
    user.find("authorizedkeys").text = base64.b64encode(line.encode()).decode()


# OPNsense interface, network number and last dynamic address.
# opt1 (Services) has static addresses only.
DHCP_POOLS = (("lan", 10, 200), ("opt2", 30, 120), ("opt3", 40, 200),
              ("opt4", 50, 200), ("opt5", 60, 150), ("opt6", 70, 150))
UPDATE_LOG = "/root/privatebox-update.log"
ADGUARD = "10.10.20.10"
NAMES = ("privatebox", "adguard", "opnsense", "portainer", "semaphore", "proxmox")
# Unbound checks these certificate names. Plain DNS is never used for client lookups.
RESOLVERS = (("9.9.9.9", "dns.quad9.net"), ("149.112.112.112", "dns.quad9.net"))
FAILOVER_ALIAS = "privatebox_dns_failover"
FAILOVER_HOOK = "/usr/local/etc/rc.syshook.d/start/95-privatebox-dns"


def networks(root):
    """Use the 26.7 factory model, replacing both default allow-all rules."""
    interfaces = root.find("interfaces")
    wan = interfaces.find("wan")
    wan.find("if").text = "vtnet0"
    for name in ("ipaddrv6", "dhcp6-ia-pd-len"):
        if wan.find(name) is not None:
            wan.remove(wan.find(name))
    interfaces.remove(interfaces.find("lan"))
    add(interfaces, "lan", **{"if": "vtnet1"}, enable="1", descr="Trusted",
        ipaddr="10.10.10.1", subnet="24")
    vlans = add(root, "vlans")
    # Kea serves DHCP. It is configured over the API once the firewall is updated.
    dns = root.find("dnsmasq")
    dns.clear()
    add(dns, "enable").text = "0"
    names = ["Trusted", "Services", "Guest", "IoT_Cloud", "IoT_Local", "Cameras_Cloud", "Cameras_Local"]
    for i, name in enumerate(names):
        tag = (i + 1) * 10
        iface = f"opt{i}" if i else "lan"
        prefix = f"10.10.{tag}."
        if i:
            device = f"vlan{i-1:02d}"
            array(vlans, "vlan", **{"if": "vtnet1"}, tag=str(tag), pcp="0",
                  proto="802.1q", vlanif=device, descr=name)
            add(interfaces, iface, **{"if": device}, enable="1", descr=name,
                ipaddr=prefix+"1", subnet="24")
    rules = root.find("OPNsense/Firewall/Filter/rules")
    prototype = rules.find("rule")
    rules.clear()

    def rule(desc, iface, dest, proto="any", port="", action="pass", source=None):
        entry = copy.deepcopy(prototype)
        entry.set("uuid", str(uuid.uuid4()))
        fields = dict(interface=iface, description=desc, sequence=str(len(rules)+1),
                      action=action, source_net=source or iface, destination_net=dest,
                      protocol=proto, destination_port=port, ipprotocol="inet")
        for key, value in fields.items():
            field = entry.find(key)
            if field is None:
                field = add(entry, key)
            field.text = value
        rules.append(entry)

    rule("PrivateBox bootstrap SSH", "opt1", GATEWAY, "tcp", "22", source=HOST)
    # Block access to both listener addresses from the wrong ingress network.
    for iface in ("lan", "opt1"):
        for target in ("10.10.10.1", GATEWAY):
            rule("Protect SSH", iface, target, "tcp", "22", action="block", source="any")
    rule("Separate Guest", "lan", "10.10.30.0/24", action="block")
    rule("Trusted access", "lan", "any")
    rule("Services access", "opt1", "any")
    for i in range(2, 7):
        iface = f"opt{i}"
        for proto in ("udp", "tcp"):
            rule("AdGuard", iface, "10.10.20.10", proto, "53")
        rule("Gateway time", iface, f"10.10.{10*(i+1)}.1", "udp", "123")
        if i in (2, 3, 5):
            for subnet in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16"):
                rule("Block private destinations", iface, subnet, action="block")
            rule("Internet", iface, "any")
        # Local-only networks rely on the default deny after DNS and NTP.


def configure_reporting(root):
    """Use persistent system logs and aggregate health history on the Nano VM disk."""
    system = root.find("system")
    models = root.find("OPNsense")
    ram_logs = system.findall("use_mfs_var")
    require(len(ram_logs) == 1 and system.find("use_mfs_tmp") is not None
            and models.find("Syslog") is None and models.find("SystemHealth") is None
            and root.find("rrd") is None and root.find("syslog") is None,
            "Unexpected Nano factory logging or reporting configuration")
    # Nano checks for the presence of the element, even if its value is zero.
    system.remove(ram_logs[0])
    syslog = ET.SubElement(models, "Syslog", version="1.0.2")
    add(syslog, "general", enabled="1", loglocal="1", maxpreserve="30", maxfilesize="10")
    # Pin the 26.7 model version so the legacy rrd/enable migration cannot turn it off.
    health = ET.SubElement(models, "SystemHealth", version="1.0.0")
    add(health, "enabled").text = "1"


def seed(factory, password_hash, public):
    root = ET.fromstring(factory)
    require(root.tag == "opnsense" and len(root.findall("system/user")) == 1
            and root.findtext("system/user/name") == "root"
            and root.find("vlans") is None, "Unexpected factory configuration")
    root.remove(root.find("trigger_initial_wizard"))
    system = root.find("system")
    system.find("hostname").text = "OPNsense"
    system.find("primaryconsole").text = "serial"
    system.find("serialspeed").text = "115200"
    user = system.find("user")
    user.find("password").text = password_hash
    add(user, "authorizedkeys")
    authorize(user, public, HOST)
    ssh = system.find("ssh")
    require(ssh.find("passwordauth") is None, "Unexpected factory SSH settings")
    add(ssh, "enabled").text = "enabled"
    add(ssh, "permitrootlogin").text = "1"
    add(ssh, "interfaces").text = "opt1"
    gui = system.find("webgui")
    add(gui, "interfaces").text = "lan,opt1"
    add(gui, "noantilockout").text = "1"
    add(gui, "disablehttpredirect").text = "1"
    configure_reporting(root)
    networks(root)
    resolver = add(root.find("OPNsense"), "unboundplus")
    add(resolver, "general", enabled="1", port="53", active_interface="lan,opt1", dnssec="1")
    ET.indent(root)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def handoff(active, public):
    root = ET.fromstring(active)
    ssh = root.find("system/ssh")
    require(ssh.findtext("interfaces") == "opt1" and ssh.find("passwordauth") is None,
            "Unexpected SSH policy")
    matches = [r for r in root.findall("OPNsense/Firewall/Filter/rules/rule")
               if r.findtext("description") == "PrivateBox bootstrap SSH"]
    require(len(matches) == 1, "Missing or ambiguous bootstrap rule")
    rule = matches[0]
    require(rule.findtext("protocol", "").lower() == "tcp" and
            [rule.findtext(k) for k in ("destination_port", "interface", "source_net", "destination_net")]
            == ["22", "opt1", HOST, GATEWAY], "Unexpected bootstrap rule")
    ssh.find("interfaces").text = "lan"
    authorize(root.find("system/user[name='root']"), public, TRUSTED)
    for key, value in dict(interface="lan", source_net=TRUSTED, destination_net="10.10.10.1",
                           description="PrivateBox Trusted SSH").items():
        rule.find(key).text = value
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def build(work, iso):
    import bcrypt

    STATE.mkdir(mode=0o700)
    password = secrets.token_urlsafe(27)
    (STATE / "console").write_text(password)
    for name in ("bootstrap", "trusted"):
        command("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "privatebox-"+name,
                "-f", STATE / name)
    hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=12)).replace(b"$2b$", b"$2y$", 1)
    xml = seed((work / "factory.xml").read_bytes(), hashed.decode(), (STATE / "bootstrap.pub").read_text())
    tree = work / "seed"
    (tree / "conf").mkdir(parents=True)
    (tree / "conf/config.xml").write_bytes(xml)
    command("genisoimage", "-quiet", "-R", "-V", "PRIVATEBOX", "-o", work / "seed.iso", tree)
    # Copy to the local ISO storage without replacing an existing file.
    with iso.open("xb") as dest:
        dest.write((work / "seed.iso").read_bytes())
    args = ("isoinfo", "-R", "-i", iso)
    require(command(*args, "-f").splitlines() == [b"/conf", b"/conf/config.xml"]
            and command(*args, "-x", "/conf/config.xml") == xml, "ISO readback failed")


class Console:
    """A single bounded session. Never print or persist the serial buffer."""

    def __init__(self, vmid, password):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(3)
        self.sock.connect(f"/run/qemu-server/{vmid}.serial0")
        # Do not interrupt the boot loader. The socket may have missed earlier prompts.
        time.sleep(20)
        self.send("")
        prompt = rb"root@[^\r\n]*# "
        data = self.wait(rb"login:|Enter an option:|" + prompt, 270)
        if b"login:" in data:
            self.send("root")
            self.wait(rb"Password:", 15)
            self.send(password)
            data = self.wait(rb"Enter an option:|" + prompt, 30)
        if b"Enter an option:" in data:
            self.send("8")
            self.wait(prompt, 20)

    def send(self, value):
        self.sock.sendall(value.encode() + b"\r")

    def wait(self, pattern, seconds):
        deadline = time.monotonic() + seconds
        data = b""
        while time.monotonic() < deadline:
            try:
                chunk = self.sock.recv(8192)
            except socket.timeout:
                continue
            require(chunk, "Serial socket closed")
            data = (data + chunk)[-65536:]
            if re.search(pattern, data):
                return data
        raise Failure("Timed out waiting for the serial console")

    def run(self, cmd):
        token = secrets.token_hex(5)
        self.send(f"echo BEGIN''{token}; {cmd}; echo END''{token}")
        data = self.wait(b"END"+token.encode(), 60)
        return data.split(b"BEGIN"+token.encode())[-1].split(b"END"+token.encode())[0].decode(
            errors="ignore").replace("\r", "").strip()


def import_seed(console, work):
    require(console.run("opnsense-version").startswith("OPNsense 26.7 "), "Unexpected Nano version")
    require(console.run("ls /dev/cd0") == "/dev/cd0", "Missing seed drive")
    expected = hashlib.sha256((work / "seed/conf/config.xml").read_bytes()).hexdigest()
    mount = console.run("mktemp -d /tmp/privatebox.XXXXXXXX")
    require(re.fullmatch(r"/tmp/privatebox\.[A-Za-z0-9]{8}", mount), "Cannot create guest mount")
    require("MOUNTED" in console.run(f"mount_cd9660 -o ro /dev/cd0 {mount} && echo MOUNTED"),
            "Read-only ISO mount failed")
    try:
        require(console.run(f"sha256 -q {mount}/conf/config.xml") == expected, "Wrong guest seed")
    finally:
        require("CLEAN" in console.run(f"umount {mount} && rmdir {mount} && echo CLEAN"), "ISO unmount failed")
    require("RESTORED" in console.run("opnsense-importer cd0 && echo RESTORED").splitlines()
            and console.run("sha256 -q /conf/config.xml") == expected, "Configuration import failed")


def update(console, release):
    """Install one pinned release. OPNsense verifies the package and set signatures."""
    require(re.fullmatch(r"\d\d\.\d+\.\d+", release), "Invalid firewall release")
    series = release.rpartition(".")[0]
    # The WAN lease and DNS may lag behind the console prompt.
    for _ in range(24):
        size = console.run(f"opnsense-update -S -b -r {release}")
        if re.fullmatch(r"\d{7,}", size):
            break
        time.sleep(5)
    else:
        raise Failure("Cannot reach the OPNsense update mirror")
    # Detach from the console. Restore the default repository for later updates.
    job = (f"opnsense-update -s -n {series}/MINT/{release}/latest && opnsense-update -bkp -r {release}; "
           "rc=$?; opnsense-update -sd; echo PRIVATEBOX_UPDATE $rc")
    console.run(f"rm -f {UPDATE_LOG}; daemon -f -o {UPDATE_LOG} sh -c '{job}'")
    deadline = time.monotonic() + 1800
    while time.monotonic() < deadline:
        result = console.run(f"grep PRIVATEBOX_UPDATE {UPDATE_LOG}")
        if result:
            require(result == "PRIVATEBOX_UPDATE 0", f"Firewall update failed. See {UPDATE_LOG} on the firewall")
            # opnsense-update can hide a failed base or kernel step.
            return verify_release(console, release)
        time.sleep(10)
    raise Failure("Timed out updating the firewall")


def verify_release(console, release):
    require(re.fullmatch(rf"OPNsense {re.escape(release)}([p_]\d+)? \(amd64\)", console.run("opnsense-version")),
            "Unexpected firewall release")
    sets = console.run("cat /usr/local/opnsense/version/base /usr/local/opnsense/version/kernel")
    require(sets.split() == [release, release], "Firewall base or kernel was not updated")
    require("/latest" in console.run("grep url: /usr/local/etc/pkg/repos/OPNsense.conf") and
            "MINT" not in console.run("grep url: /usr/local/etc/pkg/repos/OPNsense.conf"),
            "Default update repository was not restored")


def verify_console(console, final):
    devices = console.run("stat -f %d / /var/log").splitlines()
    require(len(devices) == 2 and devices[0].isdigit() and devices[0] == devices[1],
            "Firewall logs are not on the persistent root filesystem")
    require("inet 10.10.10.1 netmask 0xffffff00" in console.run("ifconfig vtnet1"), "Incorrect LAN")
    vlan = console.run("ifconfig " + VLAN)
    require("inet 10.10.20.1 netmask 0xffffff00" in vlan and "vlan: 20 " in vlan and
            "parent interface: vtnet1" in vlan, "Incorrect Services VLAN")
    require("Status: Enabled" in console.run("pfctl -si | head -1"), "Packet filter disabled")
    require(console.run("pfctl -sr | grep -ic anti-lockout") == "0", "Automatic management exception")
    # OpenSSH 10.6 prints these names in mixed case.
    policy = console.run('/usr/local/sbin/sshd -T | grep -iE "^(pubkeyauthentication|passwordauthentication|kbdinteractiveauthentication) "')
    require({"passwordauthentication no", "kbdinteractiveauthentication no",
             "pubkeyauthentication yes"} <= set(policy.lower().splitlines()), "Unsafe SSH authentication")
    host = "10.10.10.1" if final else GATEWAY
    bindings = console.run("sockstat -46l -P tcp -p 22,80,443 | awk 'NR>1 {print $6}'").splitlines()
    allowed = {ip+":"+port for ip in ("127.0.0.1", "[::1]", "[fe80::1%lo0]") for port in ("22", "443")}
    allowed.update({host+":22", GATEWAY+":443", "10.10.10.1:443"})
    require(host+":22" in bindings and GATEWAY+":443" in bindings and set(bindings) <= allowed,
            "Unexpected firewall management listeners")
    pub = console.run("cut -d' ' -f1,2 /conf/sshd/ssh_host_ed25519_key.pub")
    require(re.fullmatch(r"ssh-ed25519 [0-9A-Za-z+/=]{68}", pub), "Missing SSH host identity")
    record = "privatebox-fw " + pub + "\n"
    if final:
        require((STATE / "known_hosts").read_text() == record, "Firewall identity changed")
        expected = f'from="{TRUSTED}",restrict ' + (STATE / "trusted.pub").read_text().strip()
        require(console.run("cat /root/.ssh/authorized_keys") == expected, "Trusted key handoff failed")
        require(console.run("pgrep -f 95-privatebox-dns | wc -l").strip() not in ("", "0"),
                "DNS failover watcher is not running")
        (STATE / "bootstrap").unlink()
    else:
        (STATE / "known_hosts").write_text(record)
    return console.run("sysctl -n kern.boottime").split("}")[0]


def ssh(cmd, data=b""):
    return command("ssh", "-F", "/dev/null", "-T", "-b", HOST, "-i", STATE / "bootstrap",
                   "-o", f"UserKnownHostsFile={STATE}/known_hosts", "-o", "GlobalKnownHostsFile=/dev/null",
                   "-o", "StrictHostKeyChecking=yes", "-o", "HostKeyAlias=privatebox-fw",
                   "-o", "HostKeyAlgorithms=ssh-ed25519", "-o", "IdentityAgent=none",
                   "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6",
                   "root@"+GATEWAY, cmd, data=data)


def install_failover():
    """Add the watcher over the pinned channel. It starts with the next firewall boot."""
    script = (Path(__file__).with_name("dns-failover.sh")).read_bytes()
    ssh(f"/bin/sh -c 'umask 022 && cat > {FAILOVER_HOOK} && chmod 755 {FAILOVER_HOOK}'", script)
    require(ssh(f"sha256 -q {FAILOVER_HOOK}").strip() == hashlib.sha256(script).hexdigest().encode(),
            "DNS failover script was not installed")


def transition(php):
    require(ssh("hostname").strip() == b"OPNsense.internal", "Unexpected SSH target")
    print("Creating firewall API credentials over pinned SSH", flush=True)
    payload = php.read_bytes()
    result = json.loads(ssh("/usr/local/bin/php", payload[payload.index(b"<?php"):]))
    require(result.get("result") == "ok" and result.get("key") and result.get("secret"), "API creation failed")
    (STATE / "api.json").write_text(json.dumps({"key": result["key"], "secret": result["secret"]}))
    # Obtain the actual HTTPS public key through the authenticated channel.
    pin = ssh("openssl s_client -connect 10.10.20.1:443 </dev/null | openssl x509 -pubkey -noout | openssl pkey -pubin -outform DER")
    require(len(pin) > 40, "Cannot pin the firewall API")
    (STATE / "api.pin").write_text("sha256//"+base64.b64encode(hashlib.sha256(pin).digest()).decode())
    install_failover()
    active = ssh("cat /conf/config.xml")
    updated = handoff(active, (STATE / "trusted.pub").read_text())
    digest = hashlib.sha256(updated).hexdigest().encode()
    ssh("/bin/sh -c 'umask 077 && set -C && cat > /conf/privatebox-next.xml'", updated)
    require(ssh("sha256 -q /conf/privatebox-next.xml").strip() == digest and
            ssh("cat /conf/config.xml") == active, "Staging failed or configuration changed")
    ssh("mv -f /conf/privatebox-next.xml /conf/config.xml")
    require(ssh("sha256 -q /conf/config.xml").strip() == digest, "Activation failed")


def api(path, payload=None):
    key = json.loads((STATE / "api.json").read_text())
    auth = base64.b64encode((key["key"]+":"+key["secret"]).encode()).decode()
    body = () if payload is None else ("--header", "Content-Type: application/json", "--data", json.dumps(payload))
    response = command("curl", "-q", "--noproxy", "*", "--silent", "--fail", "--max-time", "60",
                       "--insecure", "--pinnedpubkey", (STATE / "api.pin").read_text(),
                       "--header", "@-", *body, "https://"+GATEWAY+"/api/"+path,
                       data=f"Authorization: Basic {auth}\n".encode(), timeout=70)
    result = json.loads(response)
    require(isinstance(result, dict), "Unexpected API response")
    return result


def api_check():
    api("core/system/status")


def configure_dhcp():
    """Use the firewall's own Kea settings, so they stay in its backup and web interface."""
    require(api("kea/dhcpv4/search_subnet").get("rows") == [], "Unexpected existing DHCP subnets")
    for _, tag, last in DHCP_POOLS:
        prefix = f"10.10.{tag}."
        result = api("kea/dhcpv4/add_subnet", {"subnet4": {
            "subnet_id": str(tag), "subnet": prefix+"0/24", "pools": f"{prefix}100-{prefix}{last}",
            "option_data": {"routers": prefix+"1", "domain_name_servers": "10.10.20.10"},
            "ping_check": "1"}})
        require(result.get("result") == "saved", f"Cannot save DHCP subnet {tag}")
    result = api("kea/dhcpv4/set", {"dhcpv4": {"general": {
        "enabled": "1", "interfaces": ",".join(row[0] for row in DHCP_POOLS), "valid_lifetime": "86400",
        # VLAN interfaces can appear after Kea during boot.
        "service_sockets_max_retries": "5", "service_sockets_retry_wait_time": "5000"}}})
    require(result.get("result") == "saved", "Cannot save DHCP settings")
    require(api("kea/service/reconfigure", {}).get("status") == "ok", "Cannot start DHCP")
    for _ in range(10):
        if api("kea/service/status").get("status") == "running":
            break
        time.sleep(3)
    else:
        raise Failure("DHCP is not running")
    rows = api("kea/dhcpv4/search_subnet")["rows"]
    require(len(rows) == len(DHCP_POOLS) and all(row.get("ping_check") == "1" for row in rows),
            "DHCP settings readback failed")
    require(api("dnsmasq/service/status").get("status") != "running", "Unexpected second DHCP server")


def configure_dns():
    """Encrypt Unbound's lookups and prepare it to answer clients while AdGuard is down."""
    def save(path, kind, **values):
        result = api(path, {kind: values})
        require(result.get("result") == "saved", f"Cannot save {path}")

    for path in ("unbound/settings/search_dot", "unbound/settings/search_forward", "unbound/settings/search_host_override",
                 "unbound/settings/search_dnsbl", "firewall/d_nat/search_rule"):
        rows = [row for row in api(path).get("rows", []) if not row.get("is_automatic")]
        require(rows == [], f"Unexpected existing entries in {path}")
    for server, name in RESOLVERS:
        # add_forward accepts the same fields but silently stores an unencrypted forwarder.
        save("unbound/settings/add_dot", "dot", enabled="1", domain="", server=server,
             port="853", verify=name, description="PrivateBox encrypted DNS")
    rows = api("unbound/settings/search_dot").get("rows", [])
    require({(row.get("server"), row.get("verify"), row.get("port")) for row in rows} ==
            {(server, name, "853") for server, name in RESOLVERS}, "Encrypted DNS readback failed")
    for name in NAMES:
        save("unbound/settings/add_host_override", "host", enabled="1", hostname=name, domain="lan",
             rr="A", server=ADGUARD, description="PrivateBox")
    # The same two lists as AdGuard. AdGuard queries from Services. Leaving that network out keeps its own allowed sites working.
    clients = ",".join(f"10.10.{tag}.0/24" for _, tag, _ in DHCP_POOLS)
    save("unbound/settings/add_dnsbl", "blocklist", enabled="1", type="oisd0,sb", source_nets=clients,
         description="PrivateBox failover filtering")
    require(api("unbound/service/reconfigure", {}).get("status") == "ok", "Cannot apply encrypted DNS")
    # A failed list download must not stop installation. The daily job tries again.
    api("unbound/service/dnsbl", {})
    save("cron/settings/add_job", "job", enabled="1", minutes="25", hours="4", days="*", months="*", weekdays="*",
         command="unbound dnsbl", description="PrivateBox failover filtering")
    require(api("cron/service/reconfigure", {}).get("status") == "ok", "Cannot schedule the blocklist update")

    save("firewall/alias/add_item", "alias", enabled="1", name=FAILOVER_ALIAS, type="external",
         description="Filled by the PrivateBox DNS watcher while AdGuard is down")
    require(api("firewall/alias/reconfigure", {}).get("status") == "ok", "Cannot apply the failover alias")
    # pass covers only the redirected DNS connection. Filter rules stay unchanged.
    save("firewall/d_nat/add_rule", "rule", **{
        "interface": ",".join(row[0] for row in DHCP_POOLS), "ipprotocol": "inet", "protocol": "tcp/udp",
        "destination": {"network": FAILOVER_ALIAS, "port": "53"}, "target": GATEWAY, "local-port": "53",
        "pass": "pass", "natreflection": "disable", "descr": "PrivateBox DNS failover"})
    require(api("firewall/d_nat/apply", {}).get("status", "").strip().lower() == "ok",
            "Cannot apply the failover redirect")


def main(action, vmid, directory, *args):
    os.umask(0o077)
    work = Path(directory)
    if action == "build":
        build(work, Path(args[0]))
    elif action == "transition":
        transition(Path(args[0]))
    elif action == "api":
        api_check()
    elif action == "dhcp":
        configure_dhcp()
    elif action == "dns":
        configure_dns()
    else:
        require(action in ("import", "pin", "update", "final"), "Unknown provisioning step")
        password = "opnsense" if action == "import" else (STATE / "console").read_text()
        # Update and final also take the pinned release.
        release = args[-1] if action in ("update", "final") else None
        macs = args[:-1] if release else args
        console = Console(vmid, password)
        for index, mac in enumerate(macs):
            output = console.run(f"ifconfig vtnet{index} | grep ether")
            require("ether " + mac.lower() in output, "Unexpected guest NIC identity")
        if action == "import":
            import_seed(console, work)
        elif action == "update":
            update(console, release)
        else:
            if release:
                verify_release(console, release)
            boot = verify_console(console, action == "final")
            require(re.fullmatch(r"\{ sec = \d+, usec = \d+ ", boot), "Cannot verify guest boot time")
            if action == "pin":
                (work / "boot").write_text(boot)
            else:
                require(boot != (work / "boot").read_text(), "Guest did not reboot")


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except Failure as exc:
        sys.exit(str(exc))
    except sp.CalledProcessError as exc:
        sys.exit(f"{sys.argv[1]} failed in {Path(exc.cmd[0]).name} (exit {exc.returncode})")
    except Exception as exc:
        # Never include XML, credentials or command output in an exception message.
        sys.exit(f"{sys.argv[1]} failed ({type(exc).__name__})")
