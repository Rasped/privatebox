"""Simulate Proxmox and its network in a private directory. No host configuration."""

from pathlib import Path
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1] / "bootstrap"
BASH = shutil.which("bash")
BASE = """auto lo
iface lo inet loopback

auto vmbr0
iface vmbr0 inet static
    address 192.0.2.10/24
    bridge-ports nic0
"""
VERSION = "pve-manager/9.3.1/abc"


class PrepareHostTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.bin = self.root / "bin"
        self.interfaces = self.root / "etc/network/interfaces"
        self.config = self.root / "tmp/privatebox-config.conf"
        self.log = self.root / "tmp/privatebox-bootstrap.log"
        self.trace = self.root / "trace"
        self.net = self.root / "sys/class/net"
        self.ssh = self.root / "root/.ssh"
        self.cert = self.root / "etc/privatebox/certs"
        for path in (self.bin, self.interfaces.parent, self.net / "vmbr0/bridge", self.ssh,
                     self.config.parent, self.root / "etc/pve", self.root / "lib", self.root / "run"):
            path.mkdir(parents=True)
        self.interfaces.write_text(BASE)
        self.trace.touch()
        self.nic("nic0")
        (self.net / "nic0/master").touch()
        self.nic("nic1")
        (self.root / "etc/os-release").write_text("VERSION_CODENAME=trixie\n")
        (self.root / "lib/phonetic-words.txt").write_text("fixture\n")
        (self.root / "lib/password-generator.sh").write_text(
            'generate_password() { printf "fixture-%s-password" "$1"; }\n'
        )
        (self.root / "lib/pve_repositories.py").write_text("# fixture\n")
        (self.root / "proxmox-optimize.sh").write_text('echo "optimize $*" >> "$TRACE"\nexit "${OPT_STATUS:-0}"\n')
        script = (SOURCE / "prepare-host.sh").read_text().replace("$EUID", "0")
        for prefix in ("/etc/", "/sys/", "/root/", "/run/", "/tmp/privatebox-"):
            script = script.replace(prefix, str(self.root) + prefix)
        (self.root / "prepare-host.sh").write_text(script)
        self.env = {
            "ROOT": str(self.root), "TRACE": str(self.trace), "NETROOT": str(self.net),
            "HOME": str(self.root), "PATH": str(self.bin), "PYTHONNOUSERSITE": "1",
            "VERSION": VERSION, "AVAILABLE": str(26 * 1024 * 1024),
        }
        for cmd in ("awk", "bash", "cat", "chmod", "cmp", "cp", "dirname", "grep", "install",
                    "jq", "mkdir", "mktemp", "mv", "openssl", "rm", "ssh-keygen", "touch"):
            (self.bin / cmd).symlink_to(shutil.which(cmd))
        self.stub("python3", f'if [[ "$*" == "-I -c import bcrypt" ]]; then exit 0; fi\nexec {sys.executable} "$@"')
        (self.bin / "stat").symlink_to(shutil.which("gstat") or shutil.which("stat"))
        for tool in ("ethtool", "genisoimage", "bzip2", "wget", "curl"):
            self.stub(tool, "exit 2")
        self.stub("hostname", "echo pve")
        self.stub("flock", "exit 0")
        self.stub("pveversion", 'echo "$VERSION"')
        self.stub("pvesh", """
            [[ "$1 $2 $3" == "get /cluster/nextid --vmid" && "$4" != "$BUSY" ]] || exit 1
            echo "$4"
        """)
        self.stub("pvesm", """
            echo "Name Type Status Total Used Available %"
            echo "local-lvm lvmthin ${STATUS:-active} 100000000 10000000 $AVAILABLE 10%"
        """)
        self.stub("df", 'echo Filesystem; echo "disk 100000000 10000000 ${STAGING:-8000000} 10% /"')
        self.stub("pveum", """
            if [[ "$1 $2" == "user list" ]]; then echo "${USERS:-[]}"; exit 0; fi
            echo "$*" >> "$TRACE"
            case "$1 $2" in
                "user add") [[ -z "$USER_RACE" ]] ;;
                "user delete") exit 0 ;;
                "user token")
                    [[ "$3" == add && "$*" == *"--privsep 1"* ]] || exit 1
                    if [[ -n "$BAD_TOKEN" ]]; then echo "fixture-secret"; exit 1; fi
                    echo '{"full-tokenid":"automation@pve!ansible","value":"fixture-secret"}' ;;
                "acl modify") [[ -z "$BAD_ACL" && "$*" == *"--tokens automation@pve!ansible"* ]] ;;
                *) exit 1 ;;
            esac
        """)
        self.stub("apt-get", 'echo "apt $*" >> "$TRACE"; exit 1')
        self.stub("ip", """
            case "$*" in
                "-4 route show default") echo "default via 192.0.2.1 dev ${WAN:-vmbr0}" ;;
                "-4 -o addr show dev vmbr0 scope global") echo "2: vmbr0 inet 192.0.2.10/24" ;;
                "-o addr show dev "*" scope global") exit 0 ;;
                "-4 -o addr show"*) echo "$EXTRA_ADDRESS"
                    if [[ -d "$NETROOT/vmbr1.20" && -z "$NO_ADDRESS" ]]; then
                        echo "3: vmbr1.20@vmbr1 inet 10.10.20.20/24"
                    fi ;;
                "-d -o link show dev vmbr1.20") echo "3: vmbr1.20@vmbr1: <UP> vlan protocol 802.1Q id 20 " ;;
                *) exit 1 ;;
            esac
        """)
        self.stub("ifquery", """
            case "$1" in
                -a) cat "$ROOT/etc/network/interfaces" ;;
                -i) [[ -z "$INVALID_NETWORK" ]] ;;
                *) awk -v target="$1" '
                  $1=="iface" {matched=($2==target)}
                  matched {print; found=1}
                  END {exit !found}' "$ROOT/etc/network/interfaces" ;;
            esac
        """)
        self.stub("ifup", """
            echo "up $*" >> "$TRACE"
            if [[ "$*" == "--with-depends vmbr1" ]]; then
                shift
                if [[ -z "$PORT_DOWN" ]]; then
                    echo 0x1003 > "$NETROOT/${PRIVATEBOX_LAN_NIC:-nic1}/flags"
                fi
            fi
            if [[ -n "$EXTERNAL_EDIT" ]]; then echo '# another process' >> "$ROOT/etc/network/interfaces"; fi
            if [[ "$1" == vmbr1 ]]; then
                mkdir -p "$NETROOT/vmbr1/bridge" "$NETROOT/vmbr1/brif/${PRIVATEBOX_LAN_NIC:-nic1}"
                echo 1 > "$NETROOT/vmbr1/bridge/vlan_filtering"
            elif [[ "$1" == vmbr1.20 && -z "$VLAN_FAIL" ]]; then
                mkdir -p "$NETROOT/vmbr1.20"
            else exit 1; fi
        """)
        self.stub("ifdown", 'echo "down $1" >> "$TRACE"')

    def nic(self, name):
        (self.net / name / "device").mkdir(parents=True)
        (self.net / name / "flags").write_text("0x1002")
        (self.net / name / "carrier").write_text("0\n")
        (self.net / name / "type").write_text("1\n")

    def stub(self, name, body):
        path = self.bin / name
        path.write_text(f"#!{BASH}\n{body}\n")
        path.chmod(0o755)

    def invoke(self, *args, **env):
        result = subprocess.run(
            [BASH, "prepare-host.sh", *args], cwd=self.root, env=dict(self.env, **env),
            capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL,
        )
        output = result.stdout + result.stderr
        if self.log.exists():
            output += self.log.read_text()
        for value in ("fixture-secret", "fixture-admin-password", "fixture-services-password"):
            self.assertNotIn(value, output)
        return result

    def assert_unchanged(self):
        self.assertEqual(self.interfaces.read_text(), BASE)
        self.assertEqual(self.trace.read_text(), "")
        self.assertFalse(self.config.exists())
        self.assertFalse(self.log.exists())
        self.assertFalse(self.cert.exists())
        self.assertFalse(list(self.ssh.iterdir()))

    def test_preview(self):
        (self.bin / "genisoimage").unlink()
        result = self.invoke("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("genisoimage", result.stdout)
        self.assertIn("nic1", result.stdout)
        self.assert_unchanged()

    def test_overlapping_subnets_and_secondary_addresses(self):
        for cidr in ("10.10.70.17/28", "10.10.20.199/24", "10.0.0.4/8", "10.10.8.1/22"):
            with self.subTest(cidr=cidr):
                result = self.invoke(EXTRA_ADDRESS="2: vmbr0 inet " + cidr)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("overlaps", result.stderr)
                self.assert_unchanged()
        self.assertEqual(self.invoke("--dry-run", EXTRA_ADDRESS="2: vmbr0 inet 10.10.11.1/24").returncode, 0)
        self.assert_unchanged()

    def test_plugged_lan_before_setup_and_during_activation(self):
        (self.net / "nic1/carrier").write_text("1")
        (self.net / "nic1/flags").write_text("0x1003")
        result = self.invoke()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Unplug", result.stderr)
        self.assert_unchanged()
        (self.net / "nic1/flags").write_text("0x1002")
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertIn("down vmbr1", self.trace.read_text())
        self.assertEqual(self.interfaces.read_text(), BASE)
        self.assertNotIn("user add", self.trace.read_text())

    def test_safety_checks_precede_package_install(self):
        (self.bin / "genisoimage").unlink()
        for env in ({"BUSY": "100"}, {"BUSY": "9000"},
                    {"AVAILABLE": "512"}, {"AVAILABLE": str(25 * 1024 * 1024)}, {"AVAILABLE": "bad"}, {"STAGING": "1000"},
                    {"STATUS": "inactive"}, {"VERSION": "pve-manager/8.4.0/abc"},
                    {"USERS": '[{"userid":"automation@pve"}]'}, {"USERS": "invalid"},
                    {"WAN": "vmbr1"}, {"EXTRA_ADDRESS": "2: vmbr0 inet 10.10.20.20/24"}):
            with self.subTest(env=env):
                self.assertNotEqual(self.invoke(**env).returncode, 0)
                self.assert_unchanged()

    def test_optimizer_refresh_on_ve9(self):
        result = self.invoke(PRIVATEBOX_OPTIMIZE_HOST="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.trace.read_text().splitlines()[0], "optimize --apply")

    def test_optimizer_switch_preview_and_failure(self):
        result = self.invoke("--dry-run", PRIVATEBOX_OPTIMIZE_HOST="no-subscription")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.config.exists())
        self.assertFalse(self.log.exists())
        result = self.invoke(PRIVATEBOX_OPTIMIZE_HOST="no-subscription", OPT_STATUS="100")
        self.assertEqual(result.returncode, 100)
        self.assertEqual(self.trace.read_text().splitlines(), [
            "optimize --dry-run --no-subscription", "optimize --apply --no-subscription",
        ])
        self.assertFalse(self.config.exists())
        self.assertFalse(self.cert.exists())
        self.assertEqual(self.interfaces.read_text(), BASE)

    def test_optimizer_refuses_cluster(self):
        (self.root / "etc/pve/corosync.conf").touch()
        self.assertNotEqual(self.invoke(PRIVATEBOX_OPTIMIZE_HOST="1").returncode, 0)
        self.assert_unchanged()

    def test_ambiguous_nic(self):
        self.nic("nic2")
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assert_unchanged()
        result = self.invoke(PRIVATEBOX_LAN_NIC="nic2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("bridge-ports nic2", self.interfaces.read_text())

    def test_new_bridge_activates_only_selected_port_without_carrier(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("up --with-depends vmbr1", self.trace.read_text().splitlines())
        self.assertEqual((self.net / "nic1/flags").read_text().strip(), "0x1003")
        self.assertEqual((self.net / "nic0/flags").read_text(), "0x1002")

    def test_lan_port_still_down_rolls_back(self):
        result = self.invoke(PORT_DOWN="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("LAN port nic1", result.stderr)
        self.assertEqual(self.interfaces.read_text(), BASE)
        self.assertIn("down vmbr1", self.trace.read_text())
        self.assertNotIn("user add", self.trace.read_text())

    def test_preserve_conflicting_bridge(self):
        data = BASE + "\niface vmbr1 inet manual\n    bridge-ports none\n"
        self.interfaces.write_text(data)
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertEqual(self.interfaces.read_text(), data)
        self.assertEqual(self.trace.read_text(), "")

    def test_network_failure_restores_config(self):
        result = self.invoke(VLAN_FAIL="yes")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.interfaces.read_text(), BASE)
        self.assertIn("down vmbr1", self.trace.read_text())
        self.assertFalse(self.config.exists())

    def test_external_changes_preserved_on_failure(self):
        result = self.invoke(EXTERNAL_EDIT="1", VLAN_FAIL="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("changed independently", result.stderr)
        self.assertIn("# another process", self.interfaces.read_text())
        self.assertNotIn("down ", self.trace.read_text())

    def test_existing_network_and_real_generator(self):
        for name in ("password-generator.sh", "phonetic-words.txt"):
            shutil.copyfile(SOURCE / "lib" / name, self.root / "lib" / name)
        for cmd in ("tr", "head", "fold", "shuf"):
            (self.bin / cmd).symlink_to(shutil.which(cmd) or shutil.which("g" + cmd))
        existing = BASE + """
auto vmbr1
iface vmbr1 inet manual
    bridge-ports nic1
    bridge-vlan-aware yes
auto vmbr1.20
iface vmbr1.20 inet static
    address 10.10.20.20/24
"""
        self.interfaces.write_text(existing)
        (self.net / "vmbr1/brif/nic1").mkdir(parents=True)
        (self.net / "vmbr1/bridge").mkdir()
        (self.net / "vmbr1/bridge/vlan_filtering").write_text("1\n")
        (self.net / "vmbr1.20").mkdir()
        self.assertNotEqual(self.invoke("--dry-run").returncode, 0)
        (self.net / "nic1/flags").write_text("0x1003")
        other = self.net / "vmbr1/brif/extra"
        other.mkdir()
        self.assertNotEqual(self.invoke("--dry-run").returncode, 0)
        other.rmdir()
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.interfaces.read_text(), existing)
        self.assertNotIn("up --with-depends", self.trace.read_text())
        self.assertNotIn("up vmbr", self.trace.read_text())
        self.assertFalse(list(self.interfaces.parent.glob("interfaces.privatebox.*")))
        subprocess.run([BASH, "-ec", """
            source "$1"
            [[ -n "$ADMIN_PASSWORD" && -n "$SERVICES_PASSWORD" && "$ADMIN_PASSWORD" != "$SERVICES_PASSWORD" ]]
        """, "handoff", str(self.config)], env=self.env, check=True)

    def test_invalid_network_candidate(self):
        self.assertNotEqual(self.invoke(INVALID_NETWORK="yes").returncode, 0)
        self.assertEqual(self.interfaces.read_text(), BASE)
        self.assertEqual(self.trace.read_text(), "")

    def test_missing_package_failure(self):
        (self.bin / "genisoimage").unlink()
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertIn("apt ", self.trace.read_text())
        self.assertFalse(self.config.exists())
        self.assertFalse(self.cert.exists())
        self.assertEqual(self.interfaces.read_text(), BASE)

    def test_missing_live_address(self):
        result = self.invoke(NO_ADDRESS="yes")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.interfaces.read_text(), BASE)
        self.assertNotIn("user add", self.trace.read_text())

    def test_reserved_config_and_handoff(self):
        self.config.touch(mode=0o600)
        self.log.touch(mode=0o600)
        auth = self.ssh / "authorized_keys"
        auth.write_text("ssh-ed25519 old-key privatebox@another-host\n")
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        for file in (self.config, self.log, self.cert / "privatebox.key", self.ssh / "id_ed25519"):
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
        subprocess.run([BASH, "-ec", """
            source "$1"
            [[ "$VMID" == 9000 && "$VM_STORAGE" == local-lvm && "$WAN_BRIDGE" == vmbr0 ]]
            [[ "$PROXMOX_HOST" == 10.10.20.20 && "$STATIC_IP" == 10.10.20.10 && "$GATEWAY" == 10.10.20.1 ]]
            [[ "$PROXMOX_TOKEN_ID" == 'automation@pve!ansible' && "$PROXMOX_TOKEN_SECRET" == fixture-secret ]]
            [[ "$ADMIN_PASSWORD" == fixture-admin-password && "$SERVICES_PASSWORD" == fixture-services-password ]]
        """, "handoff", str(self.config)], env=self.env, check=True)
        self.assertIn("old-key", auth.read_text())
        self.assertEqual(self.trace.read_text().count("acl modify"), 3)
        self.assertNotIn("optimize", self.trace.read_text())
        self.assertNotIn("user delete", self.trace.read_text())
        self.assertEqual(next(self.interfaces.parent.glob("interfaces.privatebox.*")).read_text(), BASE)
        saved = self.config.read_bytes()
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertEqual(self.config.read_bytes(), saved)

    def test_no_duplicate_keys_or_network_on_retry(self):
        self.assertNotEqual(self.invoke(BAD_ACL="1").returncode, 0)
        self.assertIn("user delete automation@pve", self.trace.read_text())
        self.assertEqual(self.interfaces.read_text(), BASE)
        self.assertFalse(self.config.exists())
        # Simulate the removal of interfaces by the rollback's ifdown calls.
        for name in ("vmbr1.20", "vmbr1"):
            shutil.rmtree(self.net / name)
        auth = self.ssh / "authorized_keys"
        keys = auth.read_bytes()
        tls = (self.cert / "privatebox.crt").read_bytes()
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(auth.read_bytes(), keys)
        self.assertEqual((self.cert / "privatebox.crt").read_bytes(), tls)
        self.assertEqual(self.interfaces.read_text().count("iface vmbr1.20 "), 1)

    def test_preserve_unrelated_ssh_key(self):
        (self.ssh / "id_ed25519").write_text("untouched")
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertEqual((self.ssh / "id_ed25519").read_text(), "untouched")
        self.assertEqual(self.trace.read_text(), "")

    def test_token_error_does_not_log_secret(self):
        self.assertNotEqual(self.invoke(BAD_TOKEN="1").returncode, 0)
        self.assertFalse(self.config.exists())
        self.assertIn("user delete automation@pve", self.trace.read_text())

    def test_account_race_preserves_other_user(self):
        self.assertNotEqual(self.invoke(USER_RACE="1").returncode, 0)
        self.assertNotIn("user delete", self.trace.read_text())

    def test_refuse_symlink(self):
        self.config.symlink_to(self.trace)
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertTrue(self.config.is_symlink())
        self.assertEqual(self.trace.read_text(), "")


if __name__ == "__main__":
    unittest.main()
