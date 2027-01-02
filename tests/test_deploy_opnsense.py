"""Exercise the firewall deployment with isolated files and simulated PVE and SSH."""

import hashlib
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1] / "bootstrap"
BASH = shutil.which("bash")
IMAGE = "OPNsense-26.7-nano-amd64.img.bz2"
DATA = b"fixture image\n"
DIGEST = hashlib.sha256(DATA).hexdigest()


class FirewallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "bootstrap"
        self.bin = self.root / "bin"
        self.config = self.root / "tmp/privatebox-config.conf"
        self.helper = self.root / "lib/opnsense_nano.py"
        self.cache = self.root / "var/tmp/privatebox-nano" / IMAGE
        self.log = self.root / "var/log/privatebox/opnsense-100-deployment.log"
        self.marker = self.log.with_name("opnsense-100.deployed")
        self.trace = self.root / "trace"
        for path in (self.bin, self.root / "etc/pve", self.root / "run", self.helper.parent, self.root.parent / "ansible/files/opnsense",
                     self.config.parent, self.cache.parent.parent, self.log.parent.parent,
                     self.root / "sys/class/net/vmbr0/bridge", self.root / "sys/class/net/vmbr1/bridge",
                     self.root / "sys/class/net/vmbr7/bridge"):
            path.mkdir(parents=True)
        self.trace.touch()
        (self.root / "sys/class/net/vmbr1/brif/nic1").mkdir(parents=True)
        (self.root / "sys/class/net/nic1/device").mkdir(parents=True)
        self.carrier = self.root / "sys/class/net/nic1/carrier"
        self.carrier.write_text("0")
        self.config.write_text('WAN_BRIDGE=vmbr7\nADMIN_PASSWORD=fixture-secret\nexit 42\n')
        self.config.chmod(0o600)
        (self.root / "etc/os-release").write_text("VERSION_CODENAME=trixie\n")
        self.helper.write_text("# Synthetic Nano helper for the simulated Python command.\n")
        (self.root.parent / "ansible/files/opnsense/create-apikey.php").write_text("fixture")
        script = (SOURCE / "deploy-opnsense.sh").read_text()
        script = re.sub(r"/(etc|sys|run|var|tmp)/", lambda m: str(self.root) + m[0], script)
        script = script.replace("$EUID", "0").replace("BOOT_TIMEOUT=300", "BOOT_TIMEOUT=10")
        script = script.replace("sleep 4", "SECONDS=$((SECONDS+4))")
        script = re.sub(r"(readonly [A-Z_]*SHA256=)[a-f0-9]{64}", r"\g<1>" + DIGEST, script)
        script = script.replace("3221225472", "0")
        (self.root / "deploy-opnsense.sh").write_text(script)
        self.env = {"PATH": str(self.bin), "ROOT": str(self.root), "TRACE": str(self.trace),
                    "HOME": str(self.root), "PYTHONNOUSERSITE": "1"}
        for cmd in ("awk", "bash", "cat", "chmod", "cp", "dirname", "grep", "mkdir",
                    "mktemp", "rm", "tee", "timeout", "touch"):
            (self.bin / cmd).symlink_to(shutil.which(cmd))
        for cmd in ("stat", "mv"):
            (self.bin / cmd).symlink_to(shutil.which("g" + cmd) or shutil.which(cmd))
        if shutil.which("sha256sum"):
            (self.bin / "sha256sum").symlink_to(shutil.which("sha256sum"))
        else:
            self.stub("sha256sum", 'exec /usr/bin/shasum -a 256 "$@"')
        self.stub("pveversion", 'echo "pve-manager/${PVE:-9.3.1}/abc"')
        self.stub("flock", '[[ -z "$LOCKED" ]]')
        self.stub("pvesh", """
            [[ "$1 $2 $3" == "get /cluster/nextid --vmid" && "$4" != "$BUSY" ]] || exit 1
            if [[ "$4" == "$RACE" && -e "$ROOT/download" ]]; then exit 1; fi
            echo "${ANSWER:-$4}"
        """)
        self.stub("pvesm", """
            if [[ "$1" == path ]]; then echo "$ROOT/iso"; exit 0; fi
            echo "Name Type Status Total Used Available %"
            echo "local-lvm lvmthin ${STATUS:-active} 200000000 10000000 ${AVAILABLE:-190000000} 5%"
        """)
        self.stub("df", 'echo Filesystem; echo "disk 100000000 10000000 ${SPACE:-8000000} 10% /"')
        self.stub("ip", """
            case "$*" in
                "-4 -o addr show dev vmbr1.20") echo "3: vmbr1.20 inet ${ADDR:-10.10.20.20/24}" ;;
                "neigh show to 10.10.20.1 dev vmbr1.20") echo "10.10.20.1 lladdr ${MAC:-bc:24:11:12:34:56} REACHABLE" ;;
                *) exit 1 ;;
            esac
        """)
        self.stub("zstd", "exit 1")
        self.stub("curl", """
            echo "curl $*" >> "$TRACE"
            touch "$ROOT/download"
            while [[ $# -gt 0 && $1 != --output ]]; do shift; done
            [[ "$3" == https://pkg.opnsense.org/releases/26.7/* ]] || exit 1
            echo "${DATA:-fixture image}" > "$2"
            [[ "$FAIL" != curl ]]
        """)
        self.stub("openssl", """
            echo "$1" >> "$TRACE"
            [[ "$FAIL" != "$1" ]]
        """)
        self.stub("bzip2", 'echo raw')
        self.stub("dd", 'touch "${4#of=}"; cat >/dev/null')
        self.stub("unshare", 'echo unshare >> "$TRACE"; [[ "$FAIL" != unshare ]]')
        for cmd in ("mount", "umount", "ssh", "ssh-keygen", "isoinfo", "genisoimage"):
            self.stub(cmd, "exit 1")
        self.stub("python3", """
            if [[ "$2" == -c ]]; then exit 0; fi
            echo "helper $3" >> "$TRACE"
            [[ "$FAIL" != "$3" ]] || exit 1
            if [[ "$3" == build ]]; then touch "$6"; fi
            if [[ "$3" == final && -n "$PLUG_LAN" ]]; then echo 1 > "$ROOT/sys/class/net/nic1/carrier"; fi
        """)
        self.stub("qm", """
            echo "qm $*" >> "$TRACE"
            [[ "$1" != start || ! -e /dev/fd/7 ]] || exit 1
            [[ "$FAIL" != "$1" ]] || exit 1
            case "$1" in
                config)
                    echo "description: $(cat "$ROOT/clone")$EXTRA"
                    echo "net0: virtio=BC:24:11:12:34:55,$(cat "$ROOT/wan")"
                    echo "net1: virtio=BC:24:11:12:34:56,$(cat "$ROOT/lan")"
                    echo "serial0: socket"
                    echo "boot: order=scsi0"
                    if [[ -e "$ROOT/cd" ]]; then echo "ide2: $(cat "$ROOT/cd")"; fi ;;
                create)
                    while [[ $# -gt 0 && $1 != --description ]]; do shift; done
                    echo "$2" > "$ROOT/clone"
                    echo 'link_down=1' > "$ROOT/wan"
                    echo 'link_down=1' > "$ROOT/lan"
                    echo stopped > "$ROOT/status" ;;
                set)
                    case "$3" in
                        --net0) echo "${4#*,}" > "$ROOT/wan" ;;
                        --net1) echo "${4#*,}" > "$ROOT/lan" ;;
                        --ide2) echo "$4" > "$ROOT/cd" ;;
                        --delete) rm "$ROOT/cd" ;;
                    esac ;;
                start) echo running > "$ROOT/status" ;;
                shutdown) echo stopped > "$ROOT/status" ;;
                status) echo "status: $(cat "$ROOT/status")" ;;
                resize) exit 0 ;;
                *) exit 1 ;;
            esac
        """)
        self.stub("ping", '[[ "$FAIL" != ping && "$*" == "-I vmbr1.20 -c 1 -W 2 10.10.20.1" ]]')

    def stub(self, name, body):
        path = self.bin / name
        path.write_text(f"#!{BASH}\n{body}\n")
        path.chmod(0o755)

    def invoke(self, *args, **env):
        # A new fake PVE host on each invocation, with the same on-disk cache.
        for name in ("download", "cd", "clone", "iso"):
            (self.root / name).unlink(missing_ok=True)
        self.trace.write_text("")
        result = subprocess.run([BASH, "deploy-opnsense.sh", *args], env=dict(self.env, **env),
                                cwd=self.root, capture_output=True, text=True, timeout=15)
        self.commands = self.trace.read_text()
        output = result.stdout + result.stderr + self.commands
        if self.log.exists():
            output += self.log.read_text()
        for value in ("fixture-secret", "root/opnsense", "Password: opnsense", "-p opnsense", "--force", "--purge"):
            self.assertNotIn(value, output)
        self.assertNotIn("qm stop ", self.commands)
        self.assertNotIn("qm destroy 100", self.commands)
        self.assertFalse(list(self.cache.parent.glob("run.*")))
        return result

    def test_preview(self):
        result = self.invoke("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("WAN vmbr7", result.stdout)
        self.assertFalse(self.commands)
        for path in (self.log.parent, self.cache.parent, self.root / "run/privatebox-opnsense.lock"):
            self.assertFalse(path.exists())

    def test_connected_lan_stops_before_download_or_dhcp(self):
        self.carrier.write_text("1")
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertFalse(self.commands)
        self.carrier.write_text("0")
        result = self.invoke(PLUG_LAN="yes")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("helper final", self.commands)
        self.assertNotIn("helper dhcp", self.commands)
        self.assertFalse(self.marker.exists())

    def test_preflight_refusals(self):
        for env in ({"BUSY": "100"}, {"ANSWER": "101"}, {"PVE": "8.4"},
                    {"LOCKED": "1"}, {"ADDR": "10.10.20.2/24"}, {"OPNSENSE_VM_STORAGE": "local"},
                    {"AVAILABLE": "2"}, {"STATUS": "inactive"}, {"SPACE": "20"},
                    {"OPNSENSE_VMID": "9000"}, {"OPNSENSE_VMID": "-1"},
                    {"OPNSENSE_START": "0"}, {"OPNSENSE_VM_NAME": "bad option"}):
            with self.subTest(env=env):
                self.assertNotEqual(self.invoke(**env).returncode, 0)
                self.assertFalse(self.commands)
        self.assertFalse(self.cache.parent.exists())
        self.assertFalse(self.log.parent.exists())

    def test_occupied_id_preserves_logs_and_marker(self):
        self.log.parent.mkdir()
        self.log.write_text("original")
        self.marker.touch()
        self.assertNotEqual(self.invoke(BUSY="100").returncode, 0)
        self.assertEqual(self.log.read_text(), "original")
        self.assertTrue(self.marker.exists())

    def test_unsafe_inputs(self):
        self.config.chmod(0o644)
        self.assertNotEqual(self.invoke().returncode, 0)
        self.config.chmod(0o600)
        self.config.write_text("WAN_BRIDGE=vmbr1\n")
        self.assertNotEqual(self.invoke().returncode, 0)
        self.config.unlink()
        self.helper.write_text("")
        self.assertNotEqual(self.invoke().returncode, 0)
        self.helper.unlink()
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertFalse(self.log.exists())

    def test_symlink_cache_refused(self):
        self.cache.parent.symlink_to(self.bin)
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertFalse(self.commands)

    def test_full_install(self):
        result = self.invoke("--verbose")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(DIGEST, self.marker.read_text())
        self.assertEqual(self.cache.read_bytes(), DATA)
        self.assertIn("qm create 100", self.commands)
        self.assertIn("--net0 virtio,link_down=1 --net1 virtio,link_down=1", self.commands)
        self.assertNotIn("qmrestore", self.commands)
        order = ["dgst", "qm create", "helper build", "helper import", "--delete ide2",
                 "helper pin", "bridge=vmbr1", "helper transition", "bridge=vmbr7", "helper update",
                 "helper final", "helper api", "helper dhcp", "helper dns", "--onboot 1"]
        positions = [self.commands.index(item) for item in order]
        self.assertEqual(positions, sorted(positions))
        for path in (self.log, self.cache, self.marker):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_cached_install(self):
        self.assertEqual(self.invoke().returncode, 0)
        self.assertEqual(self.invoke("--quiet", FAIL="curl").returncode, 0)
        self.assertNotIn("curl ", self.commands)
        self.assertIn("dgst", self.commands)

    def test_invalid_images_and_failed_download(self):
        self.cache.parent.mkdir()
        self.cache.write_bytes(b"bad")
        for env in ({"DATA": "wrong"}, {"FAIL": "curl"}, {"FAIL": "dgst"}):
            self.assertNotEqual(self.invoke(**env).returncode, 0)
            self.assertNotIn("qm create", self.commands)

    def test_races_and_vm_protection(self):
        for env in ({"RACE": "100"}, {"FAIL": "create"}, {"EXTRA": "replaced"}):
            with self.subTest(env=env):
                self.assertNotEqual(self.invoke(**env).returncode, 0)
                self.assertNotIn("destroy", self.commands)
                self.assertNotIn("qm set", self.commands)
                self.assertFalse(self.marker.exists())

    def test_failed_checks_never_mark_success(self):
        self.log.parent.mkdir()
        self.marker.touch()
        cases = [{"FAIL": op} for op in ("unshare", "build", "set", "start", "import", "shutdown",
                                         "pin", "ping", "transition", "update", "final", "api", "dhcp", "dns")]
        for env in cases + [{"MAC": "00:00:00:00:00:00"}]:
            with self.subTest(env=env):
                result = self.invoke("--quiet", **env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Inspect VM", result.stderr)
                self.assertFalse(self.marker.exists())
                self.assertNotIn("--onboot 1", self.commands)
                if env.get("FAIL") not in ("update", "final", "api", "dhcp", "dns"):
                    self.assertNotIn("bridge=vmbr7", self.commands)
                if env.get("FAIL") in ("unshare", "build", "import", "pin", "shutdown"):
                    self.assertNotIn("bridge=vmbr1", self.commands)
                if "MAC" in env:
                    self.assertNotIn("helper transition", self.commands)

    def test_stage_only(self):
        self.config.unlink()
        result = self.invoke(OPNSENSE_START="false", OPNSENSE_VMID="102")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("qm create 102", self.commands)
        self.assertNotIn("bridge=", self.commands)
        self.assertIn("--onboot 0", self.commands)
        self.assertNotIn("qm start", self.commands)
        self.assertNotIn("helper ", self.commands)
        self.assertFalse(list(self.log.parent.glob("*.deployed")))
