"""Exercise the VM provisioning script with fake PVE, SSH and a disposable guest."""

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
UUID = "66778899-0011-4233-8455-112233aabbcc"
BUILD = "20261217-2695"
IMAGE = f"debian-13-genericcloud-amd64-{BUILD}.qcow2"
DATA = b"qcow fixture\n"
CONFIG = r"""WAN_BRIDGE=vmbr0
PROXMOX_IP=192.0.2.1
PROXMOX_NODE=pve
SERVICES_NETWORK=10.10.20
SERVICES_GATEWAY=10.10.20.1
SERVICES_NETMASK=24
MGMT_VM_IP=10.10.20.10
PROXMOX_SERVICES_IP=10.10.20.20
VMID=9000
VM_USERNAME=debian
VM_MEMORY=2048
VM_CORES=2
VM_DISK_SIZE=10G
VM_STORAGE=local-lvm
ADMIN_PASSWORD=fixture-admin
SERVICES_PASSWORD=fixture-services\*+1
PROXMOX_TOKEN_ID=automation@pve\!ansible
PROXMOX_TOKEN_SECRET=fixture-token
PROXMOX_API_HOST=10.10.20.20
STATIC_IP=10.10.20.10
GATEWAY=10.10.20.1
NETMASK=24
CONTAINER_HOST_IP=10.10.20.10
PROXMOX_HOST=10.10.20.20
"""


class CreateVMTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.bin = self.root / "bin"
        self.guest = self.root / "guest"
        self.trace = self.root / "trace"
        self.log = self.root / "tmp/privatebox-bootstrap.log"
        self.config = self.root / "tmp/privatebox-config.conf"
        self.cache = self.root / "var/lib/vz/template/cache"
        self.ssh = self.root / "root/.ssh"
        self.auth = self.ssh / "authorized_keys"
        self.hostkey = self.ssh / "id_ed25519"
        self.certs = self.root / "etc/privatebox/certs"
        self.uuid = self.root / "proc/sys/kernel/random/uuid"
        for path in (self.bin, self.root / "etc/pve", self.root / "run", self.uuid.parent,
                     self.config.parent, self.certs, self.ssh, self.root / "lib",
                     self.guest / "etc/ssh/sshd_config.d", self.guest / "run",
                     self.guest / "usr/local/bin", self.guest / "usr/local/lib"):
            path.mkdir(parents=True)
        self.trace.touch()
        self.config.write_text(CONFIG)
        self.config.chmod(0o600)
        self.uuid.write_text(UUID + "\n")
        self.auth.write_text("existing key\n")
        (self.root / "etc/os-release").write_text("VERSION_CODENAME=trixie\n")
        shutil.copyfile(SOURCE / "lib/semaphore-api.sh", self.root / "lib/semaphore-api.sh")
        (self.root / "setup-guest.sh").write_text('echo started > "$ROOT/started"\nexit "${JOB_STATUS:-0}"\n')
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "privatebox@pve",
                        "-f", self.hostkey], check=True)
        subprocess.run(["openssl", "req", "-x509", "-nodes", "-days", "1", "-newkey", "ec",
                        "-pkeyopt", "ec_paramgen_curve:prime256v1", "-subj", "/CN=privatebox.lan",
                        "-keyout", self.certs / "privatebox.key", "-out", self.certs / "privatebox.crt"],
                       check=True, capture_output=True)
        (self.certs / "privatebox.key").chmod(0o600)

        script = (SOURCE / "create-vm.sh").read_text()
        script = script.replace("$SCRIPT_DIR/../.git", "$SCRIPT_DIR/.git")
        # Run the actual guest install and launch heredocs under a different root.
        def relocate(match):
            prefix = self.guest if match[0] == "/run/privatebox-incoming" else self.root
            return str(prefix) + match[0]

        before, guest = script.split("<<'GUEST'", 1)
        before = re.sub(r"/run/privatebox-incoming|/(?:etc|tmp|run|proc|root|var)/", relocate, before)
        guest = re.sub(r"/(?:etc|root|run|usr/local)/", lambda m: str(self.guest) + m[0], guest)
        script = before + "<<'GUEST'" + guest
        script = script.replace("$EUID", "0").replace("BOOT_TIMEOUT=300", "BOOT_TIMEOUT=10")
        script = script.replace("sleep 5", "SECONDS=$((SECONDS+5))")
        script = re.sub(r"readonly SHA512=[a-f0-9]{128}", "readonly SHA512=" + hashlib.sha512(DATA).hexdigest(), script)
        (self.root / "create-vm.sh").write_text(script)
        self.env = {"PATH": str(self.bin), "ROOT": str(self.root), "TRACE": str(self.trace),
                    "HOME": str(self.root), "UUID": UUID, "GUEST": str(self.guest), "COPYFILE_DISABLE": "1"}
        for cmd in ("awk", "bash", "cat", "chmod", "cp", "dirname", "grep", "mkdir", "mktemp",
                    "openssl", "rm", "ssh-keygen", "tar", "tee", "timeout", "touch"):
            (self.bin / cmd).symlink_to(shutil.which(cmd))
        for cmd in ("stat", "mv", "readlink"):
            (self.bin / cmd).symlink_to(shutil.which("g" + cmd) or shutil.which(cmd))
        if shutil.which("sha512sum"):
            (self.bin / "sha512sum").symlink_to(shutil.which("sha512sum"))
        else:
            self.stub("sha512sum", 'exec /usr/bin/shasum -a 512 "$@"')
        self.stub("pveversion", 'echo "pve-manager/${PVE:-9.3.1}/abc"')
        self.stub("flock", '[[ -z "$LOCKED" ]]')
        self.stub("pvesh", """
            [[ "$*" == "get /cluster/nextid --vmid 9000" && -z "$BUSY" ]] || exit 1
            if [[ -e "$ROOT/download" && -n "$RACE" ]]; then exit 1; fi
            echo "${ANSWER:-9000}"
        """)
        self.stub("pvesm", """
            [[ "$*" == "status --storage local-lvm --content images" ]] || exit 1
            echo "local-lvm lvmthin ${STATUS:-active} 200000000 10000000 ${AVAILABLE:-190000000} 5%"
        """)
        self.stub("ip", """
            case "$*" in
                "-4 -o addr show dev vmbr1.20") echo "3: vmbr1.20 inet ${ADDR:-10.10.20.20/24}" ;;
                "neigh show to 10.10.20.10 dev vmbr1.20") echo "10.10.20.10 lladdr ${PEER_MAC:-bc:24:11:12:34:56} REACHABLE" ;;
                *) exit 1 ;;
            esac
        """)
        self.stub("curl", f"""
            echo "curl $*" >> "$TRACE"
            touch "$ROOT/download"
            while [[ $# -gt 0 && $1 != --output ]]; do shift; done
            [[ "$3" == https://cloud.debian.org/images/cloud/trixie/{BUILD}/{IMAGE} ]] || exit 1
            echo "${{DATA:-qcow fixture}}" > "$2"
            [[ "$FAIL" != curl ]]
        """)
        self.stub("qm", """
            echo "qm $*" >> "$TRACE"
            [[ "$1" != start || ! -e /dev/fd/7 ]] || exit 1
            [[ "$2" == 9000 && "$FAIL" != "$1" ]] || exit 1
            case "$1" in
                config)
                    echo "smbios1: uuid=${IDENTITY_OVERRIDE:-$UUID}"
                    echo "net0: virtio=BC:24:11:12:34:56,bridge=vmbr1,tag=20" ;;
                status)
                    if [[ -n "$DELAY" && ! -e "$ROOT/polled" ]]; then
                        touch "$ROOT/polled"; echo "status: stopped"
                    else echo "status: ${VM_STATUS:-running}"; fi ;;
                create|resize|set|start) exit 0 ;;
                *) exit 1 ;;
            esac
        """)
        self.stub("ssh", """
            echo "ssh $*" >> "$TRACE"
            [[ "$*" == *"debian@10.10.20.10 "* && "$FAIL" != ssh ]] || exit 1
            if [[ "${!#}" == "sudo -n cat /sys/class/dmi/id/product_uuid" ]]; then
                [[ "$*" == *"StrictHostKeyChecking=accept-new"* ]] || exit 1
                echo "${REMOTE:-$UUID}"
                exit 0
            fi
            [[ "$*" == *"StrictHostKeyChecking=yes"* ]] || exit 1
            case "${!#}" in
                "sudo -n cloud-init status --wait") [[ "$FAIL" != init ]] ;;
                "sudo -n sh -ec "*)
                    [[ "$FAIL" != transfer ]] || exit 1
                    mkdir "$GUEST/run/privatebox-incoming" && tar -C "$GUEST/run/privatebox-incoming" -xf - ;;
                "sudo -n bash -s") exec bash -s ;;
                *) exit 1 ;;
            esac
        """)
        self.stub("install", """
            echo "install $*" >> "$TRACE"
            if [[ "$3" == -o ]]; then
                [[ "$4 $5 $6" == "1001 -g 0" ]] || exit 1
                set -- "$1" "$2" "${@:7}"
            fi
            exec """ + (shutil.which("ginstall") or shutil.which("install")) + ' "$@"')
        self.stub("chpasswd", 'read -r entry; [[ "$entry" == debian:fixture-admin ]]')
        self.stub("sshd", '[[ "$1" == -t && "$FAIL" != sshd ]]')
        self.stub("systemctl", '[[ "$*" == "reload ssh" ]]')
        self.stub("systemd-run", """
            [[ "$1" == --unit=privatebox-setup && "$FAIL" != launch ]] || exit 1
            shift 2
            bash -c "${!#}"
            exit 0
        """)

    def stub(self, name, body):
        path = self.bin / name
        path.write_text(f"#!{BASH}\n{body}\n")
        path.chmod(0o755)

    def invoke(self, *args, **env):
        (self.root / "download").unlink(missing_ok=True)
        self.trace.write_text("")
        result = subprocess.run([BASH, "create-vm.sh", *args], env=dict(self.env, **env), cwd=self.root,
                                capture_output=True, text=True, timeout=15)
        self.commands = self.trace.read_text()
        output = result.stdout + result.stderr + self.commands
        if self.log.exists():
            output += self.log.read_text()
        for value in ("fixture-admin", "fixture-token", "fixture-services", "PRIVATE KEY", "qm destroy",
                      "qm stop", "--cipassword", "--cicustom", "StrictHostKeyChecking=no"):
            self.assertNotIn(value, output)
        self.assertFalse(list(self.cache.glob(".privatebox.*")))
        self.assertFalse(list((self.root / "run").glob("privatebox-vm.*")))
        return result

    def test_preview(self):
        result = self.invoke("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("No changes", result.stdout)
        self.assertFalse(self.commands)
        self.assertFalse(self.cache.exists())
        self.assertFalse(self.log.exists())
        self.assertFalse(list((self.root / "run").iterdir()))
        self.assertEqual(self.auth.read_text(), "existing key\n")

    def test_guest_handoff(self):
        result = self.invoke("--verbose", DELAY="yes")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("qm create 9000", self.commands)
        self.assertIn(f"--scsi0 local-lvm:0,import-from={self.cache / IMAGE}", self.commands)
        self.assertIn("--boot order=scsi0", self.commands)
        self.assertIn(f"--sshkeys {self.hostkey}.pub", self.commands)
        self.assertNotIn("--ciuser", self.commands)
        self.assertIn("--ipconfig0 ip=10.10.20.10/24,gw=10.10.20.1", self.commands)
        self.assertIn("qm resize 9000 scsi0 10G", self.commands)
        self.assertIn("qm set 9000 --onboot 1", self.commands)
        self.assertIn("install -m 400 -o 1001 -g 0", self.commands)
        self.assertTrue((self.root / "started").exists())
        self.assertIn("Match User debian", (self.guest / "etc/ssh/sshd_config.d/00-privatebox.conf").read_text())
        self.assertFalse((self.guest / "run/privatebox-incoming").exists())
        self.assertEqual((self.cache / IMAGE).read_bytes(), DATA)
        config = self.guest / "etc/privatebox/config.env"
        self.assertNotIn("VM_STORAGE", config.read_text())
        self.assertIn(r"PROXMOX_TOKEN_ID=automation@pve\!ansible", config.read_text())
        self.assertIn(r"SERVICES_PASSWORD=fixture-services\*+1", config.read_text())
        self.assertEqual((self.guest / "usr/local/lib/semaphore-api.sh").read_bytes(),
                         (SOURCE / "lib/semaphore-api.sh").read_bytes())
        key = self.guest / "root/.credentials/proxmox_ssh_key"
        self.assertNotEqual(self.hostkey.read_bytes(), key.read_bytes())
        public = subprocess.check_output(["ssh-keygen", "-y", "-f", key], text=True).split()[1]
        self.assertIn(f'restrict,pty,from="10.10.20.10" ssh-ed25519 {public} privatebox-semaphore-{UUID}', self.auth.read_text())
        self.assertTrue(self.auth.read_text().startswith("existing key\n"))
        for path, mode in ((self.log, 0o600), (config, 0o600), (key, 0o600),
                           (self.guest / "etc/privatebox/certs/privatebox.key", 0o400)):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)

    def test_local_playbooks_travel_with_private_setup(self):
        pack = self.root / ".git/playbooks.pack"
        pack.parent.mkdir()
        pack.write_bytes(b"fixture pack")
        revision = "a" * 40
        result = self.invoke(PRIVATEBOX_LOCAL_COMMIT=revision)
        self.assertEqual(result.returncode, 0, result.stderr)
        staged = self.guest / "run/privatebox-playbooks.pack"
        self.assertEqual(staged.read_bytes(), pack.read_bytes())
        self.assertEqual(stat.S_IMODE(staged.stat().st_mode), 0o600)
        self.assertIn("LOCAL_PLAYBOOK_COMMIT=" + revision,
                      (self.guest / "etc/privatebox/config.env").read_text())

    def test_preflight_guards(self):
        for env in ({"PVE": "8.4"}, {"BUSY": "1"}, {"ANSWER": "9001"}, {"LOCKED": "1"},
                    {"AVAILABLE": "1000"}, {"STATUS": "inactive"}, {"ADDR": "10.10.20.21/24"}):
            with self.subTest(env=env):
                self.assertNotEqual(self.invoke(**env).returncode, 0)
                self.assertFalse(self.commands)
        self.assertNotEqual(self.invoke("--unknown").returncode, 0)
        self.assertFalse(self.log.exists())

    def test_untrusted_or_incomplete_config(self):
        self.config.chmod(0o644)
        self.assertNotEqual(self.invoke().returncode, 0)
        self.config.chmod(0o600)
        for text in (CONFIG + 'X=$(touch "$ROOT/executed")\n', CONFIG + "VMID=9000\n",
                     CONFIG.replace("VMID=9000", "VMID=100"), CONFIG.replace("fixture-token", ""),
                     CONFIG.replace("10.10.20.10", "10.10.10.10"), CONFIG.replace("10G", "-1G")):
            self.config.write_text(text)
            self.assertNotEqual(self.invoke().returncode, 0)
            self.assertFalse(self.commands)
        self.assertFalse((self.root / "executed").exists())

    def test_private_files(self):
        self.log.symlink_to(self.trace)
        self.assertNotEqual(self.invoke().returncode, 0)
        self.log.unlink()
        self.auth.unlink()
        self.auth.symlink_to(self.trace)
        self.assertNotEqual(self.invoke().returncode, 0)
        self.auth.unlink()
        self.auth.write_text("ok")
        tls = self.certs / "privatebox.key"
        tls.chmod(0o644)
        self.assertNotEqual(self.invoke().returncode, 0)
        tls.chmod(0o600)
        (self.root / "lib/semaphore-api.sh").unlink()
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertFalse(self.commands)

    def test_invalid_images_and_failed_download(self):
        self.cache.mkdir(parents=True)
        cached = self.cache / IMAGE
        cached.write_bytes(b"old")
        for env in ({"DATA": "corrupt"}, {"FAIL": "curl"}):
            self.assertNotEqual(self.invoke(**env).returncode, 0)
            self.assertNotIn("qm create", self.commands)
            self.assertEqual(cached.read_bytes(), b"old")
        self.assertNotEqual(self.invoke(RACE="1").returncode, 0)
        self.assertIn("curl ", self.commands)
        self.assertNotIn("qm create", self.commands)
        self.assertEqual(cached.read_bytes(), DATA)
        self.assertNotEqual(self.invoke(FAIL="create").returncode, 0)
        self.assertNotIn("curl ", self.commands)
        self.assertIn("qm create", self.commands)

    def test_existing_offline_image(self):
        self.cache.mkdir(parents=True)
        old_name = self.cache / "debian-13-genericcloud-amd64.qcow2"
        old_name.write_bytes(DATA)
        result = self.invoke("--quiet", FAIL="curl", JOB_STATUS="3")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("curl ", self.commands)
        self.assertIn(f"import-from={old_name}", self.commands)
        self.assertEqual((self.guest / "etc/privatebox-install-complete").read_text(), "ERROR\n")

    def test_no_transfer_to_unverified_guest(self):
        for env in ({"FAIL": "create"}, {"FAIL": "resize"}, {"FAIL": "start"}, {"VM_STATUS": "stopped"},
                    {"FAIL": "ssh"}, {"FAIL": "init"}, {"REMOTE": "other-vm"},
                    {"IDENTITY_OVERRIDE": "replacement"}, {"PEER_MAC": "00:00:00:00:00:00"}):
            with self.subTest(env=env):
                result = self.invoke("--quiet", **env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Inspect VM 9000", result.stderr)
                self.assertNotIn("tar -C", self.commands)
                self.assertNotIn("--onboot 1", self.commands)
                if "IDENTITY_OVERRIDE" in env:
                    self.assertNotIn("qm resize", self.commands)
                self.assertEqual(self.auth.read_text(), "existing key\n")

    def test_transfer_install_and_launch_failures(self):
        for phase in ("transfer", "sshd", "set", "launch"):
            with self.subTest(phase=phase):
                result = self.invoke(FAIL=phase)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((self.root / "started").exists())
                if phase == "launch":
                    self.assertIn(f"privatebox-semaphore-{UUID}", result.stderr)
                else:
                    self.assertEqual(self.auth.read_text(), "existing key\n")
