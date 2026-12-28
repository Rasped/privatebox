"""Orchestrator tests with fake host commands, disposable paths and the real verifier."""

import errno
import fcntl
import os
from pathlib import Path
import pty
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest

SOURCE = Path(__file__).resolve().parents[1] / "bootstrap"
BASH = shutil.which("bash")
PASSWORDS = ("fake-admin-password", "fake-services-password")


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "bootstrap"
        self.root.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.config = self.root / "privatebox-config.conf"
        self.log = self.root / "privatebox-bootstrap.log"
        self.state = self.root / "state"
        self.checkpoint = self.state / "guest.conf"
        self.lock = self.root / "lock"
        self.trace = self.root / "trace"
        self.trace.touch()
        self.env = {
            "PATH": str(self.bin),
            "HOME": str(self.root),
            "TRACE": str(self.trace),
            "CONFIG": str(self.config),
            "PRIVATEBOX_GUEST_TIMEOUT": "10",
            "PRIVATEBOX_VERIFY_TIMEOUT": "10",
        }
        for cmd in ("bash", "dirname", "install", "mktemp", "timeout", "chmod", "cat",
                    "grep", "sed", "tail", "awk", "date", "mv", "rm", "sleep"):
            (self.bin / cmd).symlink_to(shutil.which(cmd))
        for name in ("bootstrap.sh", "verify-install.sh"):
            script = (SOURCE / name).read_text()
            script = script.replace("/tmp/privatebox-", f"{self.root}/privatebox-")
            script = script.replace("/run/privatebox-bootstrap.lock", str(self.lock))
            script = script.replace("/var/lib/privatebox/bootstrap", str(self.state))
            script = script.replace("$EUID", "0").replace("/etc/pve", str(self.root))
            (self.root / name).write_text(script)
        for file in ("lib/password-generator.sh", "lib/phonetic-words.txt", "lib/semaphore-api.sh",
                     "proxmox-optimize.sh", "lib/opnsense_nano.py", "../ansible/files/opnsense/create-apikey.php", "setup-guest.sh"):
            path = self.root / file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# present\n")
        (self.root / "prepare-host.sh").write_text("""
            echo prepare >> "$TRACE"
            cat > "$CONFIG" <<'EOF'
VMID=9000
VM_USERNAME=debian
STATIC_IP=10.10.20.10
ADMIN_PASSWORD=fake-admin-password
SERVICES_PASSWORD=fake-services-password
PROXMOX_TOKEN_SECRET=fake-pve-secret
EOF
            if [[ -n "$BAD_CONFIG" ]]; then echo 'STATIC_IP=""' >> "$CONFIG"; fi
        """)
        (self.root / "deploy-opnsense.sh").write_text("""
            echo "firewall $*" >> "$TRACE"
            exit "${FIREWALL_STATUS:-0}"
        """)
        (self.root / "create-vm.sh").write_text("""
            [[ ! -e /dev/fd/8 ]] || exit 1
            echo "create $*" >> "$TRACE"
        """)
        self.stub("pvesh", """
            [[ "$1 $2 $3" == "get /cluster/nextid --vmid" ]] || exit 3
            [[ "$4" != "$OCCUPIED" ]] || exit 1
            if [[ "$4" == "$LATE" && -s "$CONFIG" ]]; then exit 1; fi
            echo "$4"
        """)
        self.stub("flock", """
import fcntl, sys
try:
    fcntl.flock(int(sys.argv[-1]), fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(1)
""", sys.executable)
        self.stub("qm", """
            [[ "$1" == status ]] || exit 2
            echo "status: ${VM_STATUS:-running}"
        """)
        self.stub("ssh", """
            case "$*" in
                *privatebox-install-complete*)
                    if [[ "$SSH_STALL" == yes ]]; then exec sleep 30; fi
                    printf 'PROGRESS:Installing services\\n%s\\n' "${MARKER:-SUCCESS}" ;;
                *) exit 0 ;;
            esac
        """)
        self.stub("curl", """
            case "$*" in
                *api/status*) [[ -z "$UNHEALTHY" ]] ;;
                *api/ping*) exit 0 ;;
                *auth/login*) echo semaphore ;;
                *api/projects*) echo PrivateBox ;;
                *) exit 2 ;;
            esac
        """)

    def stub(self, name, body, interpreter=BASH):
        path = self.bin / name
        path.write_text(f"#!{interpreter}\n{body}\n")
        path.chmod(0o755)

    def invoke(self, *args, tty=False, **extra):
        stdout = subprocess.PIPE
        if tty:
            master, stdout = pty.openpty()
            self.addCleanup(os.close, master)
            terminal = bytearray()

            def drain_terminal():
                # Read as the installer prints so a full PTY cannot block it.
                try:
                    while chunk := os.read(master, 4096):
                        terminal.extend(chunk)
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise

            reader = threading.Thread(target=drain_terminal, daemon=True)
            reader.start()
        try:
            result = subprocess.run(
                [BASH, "bootstrap.sh", *args], env=dict(self.env, **extra),
                cwd=self.root, text=True, stdin=subprocess.DEVNULL, stdout=stdout,
                stderr=subprocess.PIPE, timeout=15
            )
        finally:
            if tty:
                os.close(stdout)
                reader.join(timeout=3)
        if tty:
            self.assertFalse(reader.is_alive())
            result.stdout = terminal.decode()
        for value in (*PASSWORDS, "fake-pve-secret"):
            self.assertNotIn(value, result.stderr)
            if not tty:
                self.assertNotIn(value, result.stdout)
            if self.log.exists():
                self.assertNotIn(value, self.log.read_text())
        return result

    def assert_no_changes(self):
        self.assertFalse(self.lock.exists())
        self.assertFalse(self.log.exists())
        self.assertFalse(self.config.exists())
        self.assertFalse(self.state.exists())
        self.assertEqual(self.trace.read_text(), "")

    def test_preview(self):
        result = self.invoke("--dry-run", "--quiet")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("No changes", result.stdout)
        self.assert_no_changes()

    def test_bad_arguments(self):
        self.assertNotEqual(self.invoke("--dry-run", "--setup-proxmox-api").returncode, 0)
        self.assertNotEqual(self.invoke(PRIVATEBOX_VERIFY_TIMEOUT="0").returncode, 0)
        self.assertNotEqual(self.invoke("--resume").returncode, 0)
        self.assert_no_changes()

    def test_required_firewall(self):
        self.assertNotEqual(self.invoke(OPNSENSE_START="false").returncode, 0)
        self.assert_no_changes()
        (self.root / "deploy-opnsense.sh").unlink()
        result = self.invoke()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("deploy-opnsense.sh", result.stderr)
        self.assert_no_changes()

    def test_vm_protection(self):
        for vmid in ("100", "9000"):
            self.assertNotEqual(self.invoke(OCCUPIED=vmid).returncode, 0)
        self.assert_no_changes()
        self.assertNotEqual(self.invoke(LATE="100").returncode, 0)
        self.assertEqual(self.trace.read_text(), "prepare\n")

    def test_exclusive_lock(self):
        with self.lock.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertNotEqual(self.invoke().returncode, 0)
        self.assertEqual(self.trace.read_text(), "")

    def test_preserve_existing_files(self):
        self.config.write_text("stale data")
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertEqual(self.config.read_text(), "stale data")
        self.config.unlink()
        self.log.symlink_to(self.trace)
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertEqual(self.trace.read_text(), "")

    def test_incomplete_configuration(self):
        self.assertNotEqual(self.invoke(BAD_CONFIG="1").returncode, 0)
        self.assertFalse(self.config.exists())
        self.assertEqual(self.trace.read_text(), "prepare\n")

    def test_child_failure(self):
        result = self.invoke("--quiet", FIREWALL_STATUS="36")
        self.assertEqual(result.returncode, 36, result.stderr)
        self.assertEqual(self.trace.read_text(), "prepare\nfirewall --quiet\n")
        self.assertFalse(self.config.exists())
        self.assertFalse(self.checkpoint.exists())
        self.assert_credentials()

    def assert_credentials(self):
        files = list(self.state.glob("credentials.*"))
        self.assertEqual(len(files), 1)
        self.assertEqual(stat.S_IMODE(files[0].stat().st_mode), 0o600)
        for value in PASSWORDS:
            self.assertIn(value, files[0].read_text())
        self.assertNotIn("fake-pve-secret", files[0].read_text())

    def test_success_and_private_output(self):
        result = self.invoke("--verbose")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.trace.read_text(), "prepare\nfirewall --verbose\ncreate --verbose\n")
        self.assertEqual(result.stdout.count("Installing services"), 1)
        self.assertIn("Installation complete.", result.stdout)
        self.assertFalse(self.config.exists())
        self.assertFalse(self.checkpoint.exists())
        self.assertEqual(stat.S_IMODE(self.log.stat().st_mode), 0o600)
        self.assert_credentials()

    def test_interactive_credentials(self):
        result = self.invoke("--quiet", tty=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        for value in PASSWORDS:
            self.assertEqual(result.stdout.count(value), 1)
        self.assertFalse(list(self.state.glob("credentials.*")))

    def test_guest_progress_redacts_passwords(self):
        result = self.invoke(MARKER=f"PROGRESS:{' '.join(PASSWORDS)}\nSUCCESS")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[redacted] [redacted]", result.stdout)

    def test_guest_error_and_retry(self):
        result = self.invoke("--quiet", MARKER="ERROR")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--resume", result.stderr)
        self.assertFalse(self.config.exists())
        self.assertEqual(stat.S_IMODE(self.checkpoint.stat().st_mode), 0o600)
        self.assertNotIn("fake-pve-secret", self.checkpoint.read_text())
        original = self.trace.read_text()
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertNotEqual(self.invoke("--resume", VM_STATUS="stopped").returncode, 0)
        self.assertEqual(self.invoke("--resume", "--dry-run").returncode, 0)
        result = self.invoke("--resume")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(original, self.trace.read_text())
        self.assertFalse(self.checkpoint.exists())
        self.assert_credentials()

    def test_unhealthy_service(self):
        result = self.invoke(UNHEALTHY="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Installation complete.", result.stdout)
        self.assertNotIn("Installation verified", result.stdout)
        self.assertIn("health checks failed", result.stderr)
        self.assertTrue(self.checkpoint.exists())
        self.assertEqual(self.invoke("--resume").returncode, 0)

    def test_stalled_ssh(self):
        result = self.invoke(PRIVATEBOX_GUEST_TIMEOUT="1", SSH_STALL="yes")
        self.assertEqual(result.returncode, 124, result.stderr)
        self.assertTrue(self.checkpoint.exists())

    def test_verification_timeout(self):
        (self.root / "verify-install.sh").write_text("exec sleep 30\n")
        result = self.invoke(PRIVATEBOX_VERIFY_TIMEOUT="1")
        self.assertEqual(result.returncode, 124, result.stderr)
        self.assertTrue(self.checkpoint.exists())

    def test_verifier_status(self):
        verify = self.root / "verify-install.sh"
        verify.write_text("exit 45\n")
        self.assertEqual(self.invoke().returncode, 45)
        verify.write_text("exit 0\n")
        self.assertNotEqual(self.invoke("--resume").returncode, 0)
        self.assertTrue(self.checkpoint.exists())


if __name__ == "__main__":
    unittest.main()
