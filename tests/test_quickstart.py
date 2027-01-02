"""Exercise the quickstart wrapper against a disposable Git repo and fake PVE host."""

import fcntl
import os
from pathlib import Path
import pty
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (ROOT / "quickstart.sh").read_text()
PIN = re.search(r'DEFAULT_COMMIT="([0-9a-f]{40})"', SCRIPT)[1]
BASH = shutil.which("bash")
GIT = shutil.which("git")


class QuickstartTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.trace = self.root / "trace"
        self.trace.touch()
        self.lock = self.root / "privatebox-quickstart.lock"
        self.old = self.root / "privatebox-quickstart"
        self.old.mkdir()
        (self.old / "keep").touch()
        (self.root / "etc/pve").mkdir(parents=True)
        self.release = self.root / "etc/os-release"
        self.release.write_text("VERSION_CODENAME=trixie\n")
        self.sources = self.root / "etc/apt/sources.list.d"
        self.sources.mkdir(parents=True)
        for name in ("ceph.sources", "pve-enterprise.sources", "proxmox.sources"):
            (self.sources / name).write_text("Suites: trixie\n")

        self.env = {
            "PATH": str(self.bin),
            "HOME": str(self.root),
            "GIT_CONFIG_NOSYSTEM": "1",
            "TRACE": str(self.trace),
            "ROOT": str(self.root),
        }
        for cmd in ("bash", "cat", "dirname", "git", "mktemp", "rm"):
            (self.bin / cmd).symlink_to(shutil.which(cmd))
        self.stub("ip", 'echo "default via 192.0.2.1 dev ${WAN:-vmbr0}"')
        self.stub("pveversion", 'echo "${PVE_VERSION-pve-manager/9.3.1/abc (running kernel: 7.0)}"')
        self.stub("pvesh", """
            [[ "$1 $2 $3" == "get /cluster/nextid --vmid" ]] || exit 2
            [[ "$4" != "${OCCUPIED:-}" ]] || exit 1
            if [[ "$4" == "${LATE_OCCUPIED:-}" && -f "$ROOT/fetched" ]]; then exit 1; fi
            echo "${RESPONSE-$4}"
        """)
        for cmd in ("curl", "wget", "qm"):
            self.stub(cmd, 'echo "unexpected network or VM action" >> "$TRACE"; exit 1')
        self.stub("timeout", """
            [[ "$1" == --kill-after=* && "$2" == 180s && "$GIT_TERMINAL_PROMPT" == 0 ]] || exit 2
            shift 2
            echo fetch >> "$TRACE"
            : > "$ROOT/fetched"
            exec "$@"
        """)
        self.stub("apt-get", """
            echo "apt $*" >> "$TRACE"
            [[ -z "${APT_FAIL:-}" ]] || exit 1
            if [[ "$*" == *"install -y git" ]]; then
                "$LINK" -s "$REAL_GIT" "$ROOT/bin/git"
            fi
        """)
        self.stub("logger", 'echo "$*" >> "$TRACE"')
        self.stub("flock", """
import fcntl, sys
try:
    fcntl.flock(int(sys.argv[-1]), fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(1)
""", sys.executable)

        # Only the fixture's harmless bootstrap can be fetched or executed.
        self.repo = self.root / "remote"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Test")
        (self.repo / "bootstrap").mkdir()
        (self.repo / "bootstrap/bootstrap.sh").write_text(
            'echo "bootstrap $* $OPNSENSE_VMID" >> "$TRACE"\nexit "${BOOT_STATUS:-0}"\n'
        )
        self.git("add", ".")
        self.git("commit", "-qm", "snapshot")
        self.pin = self.git("rev-parse", "HEAD")
        self.git("tag", "-a", "preview", "-m", "annotated tag")
        self.git("checkout", "-qb", "preview")
        self.git("commit", "--allow-empty", "-qm", "later branch")
        self.tip = self.git("rev-parse", "HEAD")

        # Redirect privileged paths and the UID check in a private script copy.
        # The production installer has no environment switch for skipping checks.
        self.script = self.root / "quickstart.sh"
        copy = SCRIPT.replace("$EUID", "0").replace("/etc/", f"{self.root}/etc/")
        copy = copy.replace("/tmp/privatebox-quickstart", f"{self.root}/privatebox-quickstart")
        copy = copy.replace("/run/privatebox-quickstart.lock", str(self.lock))
        copy = copy.replace("https://github.com/Rasped/privatebox", self.repo.as_uri())
        self.script.write_text(copy.replace(PIN, self.pin))

    def stub(self, name, body, interpreter=BASH):
        path = self.bin / name
        path.write_text(f"#!{interpreter}\n{body}\n")
        path.chmod(0o755)

    def git(self, *args):
        return subprocess.check_output(
            [GIT, *args], cwd=self.repo, env=self.env, text=True
        ).strip()

    def invoke(self, *args, answer=None, **extra):
        env = dict(self.env, LINK=shutil.which("ln"), REAL_GIT=GIT, **extra)
        stdin = subprocess.DEVNULL
        if answer is not None:
            master, stdin = pty.openpty()
            self.addCleanup(os.close, master)
            self.addCleanup(os.close, stdin)
            os.write(master, (answer + "\n").encode())
        return subprocess.run(
            [BASH, str(self.script), *args], cwd=self.root, env=env, stdin=stdin,
            text=True, capture_output=True, timeout=15
        )

    def tearDown(self):
        self.assertTrue((self.old / "keep").is_file())
        self.assertEqual(
            {p.name: p.read_text() for p in self.sources.iterdir()},
            {n: "Suites: trixie\n" for n in ("ceph.sources", "pve-enterprise.sources", "proxmox.sources")},
        )
        self.assertNotIn("unexpected", self.trace.read_text())

    def assert_no_changes(self):
        self.assertEqual("", self.trace.read_text())
        self.assertFalse(self.lock.exists())
        self.assertEqual([], list(self.root.glob("privatebox-quickstart.*")))

    def test_dry_run_without_git(self):
        (self.bin / "git").unlink()
        result = self.invoke("--yes", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Git is missing", result.stdout)
        self.assertIn(self.pin, result.stdout)
        self.assert_no_changes()

    def test_trial_wiring_preview(self):
        plan = self.invoke("--dry-run", PRIVATEBOX_LAN_NIC="nic7", WAN="vmbr9")
        self.assertEqual(plan.returncode, 0, plan.stderr)
        self.assertIn("dev vmbr9", plan.stdout)
        self.assertIn("LAN port: nic7", plan.stdout)
        self.assertNotEqual(self.invoke("--yes", WAN="vmbr1").returncode, 0)
        self.assert_no_changes()

    def test_dry_run_with_git(self):
        result = self.invoke("--dry-run", "--branch", "feature/test")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("feature/test", result.stdout)
        self.assertNotIn("Git is missing", result.stdout)
        self.assert_no_changes()

    def test_declined_install(self):
        (self.bin / "git").unlink()
        result = self.invoke(answer="no")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("cancelled", result.stdout)
        self.assert_no_changes()

    def test_no_terminal_requires_approval(self):
        result = self.invoke()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--yes", result.stderr)
        self.assert_no_changes()

    def test_invalid_args(self):
        for args in (["--branch"], ["--branch", "--verbose"], ["--tag", "bad..ref"],
                     ["--commit", "1234"], ["--tag", "v1", "--branch", "main"]):
            with self.subTest(args=args):
                self.assertNotEqual(self.invoke("--yes", *args).returncode, 0)
        self.assert_no_changes()

    def test_invalid_refs_without_git(self):
        (self.bin / "git").unlink()
        for ref in ("a/b.lock", "a..b", "foo/.bar", "a b", "a:b", "a*", "a?", "a\\b"):
            with self.subTest(ref=ref):
                result = self.invoke("--yes", "--branch", ref)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Invalid Git branch", result.stderr)
        self.assert_no_changes()

    def test_host_checks(self):
        for version in ("pve-manager/8.4.0/abc", "pve-manager/10.0.0/abc", "unknown", ""):
            self.assertNotEqual(self.invoke("--yes", PVE_VERSION=version).returncode, 0)
        self.release.write_text("VERSION_CODENAME=bookworm\n")
        self.assertNotEqual(self.invoke("--yes").returncode, 0)
        self.assert_no_changes()

    def test_conflicts_and_unreliable_inventory(self):
        for vmid in ("100", "9000"):
            result = self.invoke("--yes", OCCUPIED=vmid)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(vmid, result.stderr)
        self.assertNotEqual(self.invoke("--yes", OPNSENSE_VMID="222", OCCUPIED="222").returncode, 0)
        self.assertNotEqual(self.invoke("--yes", OPNSENSE_VMID="9000").returncode, 0)
        self.assertNotEqual(self.invoke("--yes", RESPONSE="unknown").returncode, 0)
        self.assert_no_changes()

    def test_concurrent_install(self):
        with self.lock.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = self.invoke("--yes")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("lock", result.stderr)
        self.assertEqual("", self.trace.read_text())

    def test_default_snapshot_and_interactive_approval(self):
        result = self.invoke(answer="yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(self.pin, result.stdout)
        self.assertIn(self.pin, self.trace.read_text())
        self.assertEqual(self.trace.read_text().count("bootstrap --quiet 100"), 1)
        self.assertFalse(Path(re.search(r"Checkout: (.*)", result.stdout)[1]).exists())

    def test_branch_tag_and_commit(self):
        for flag, ref, expected in (("--tag", "preview", self.pin), ("--branch", "preview", self.tip),
                                    ("--commit", self.pin.upper(), self.pin)):
            with self.subTest(flag=flag):
                result = self.invoke("--yes", flag, ref, "--verbose", "--no-cleanup", OPNSENSE_VMID="222")
                self.assertEqual(result.returncode, 0, result.stderr)
                path = Path(re.search(r"Checkout: (.*)", result.stdout)[1])
                self.assertEqual(self.git("-C", str(path), "rev-parse", "HEAD"), expected)
        self.assertEqual(self.trace.read_text().count("bootstrap --verbose 222"), 3)
        self.assertEqual(len(list(self.root.glob("privatebox-quickstart.*/.git"))), 3)

    def test_local_requires_one_supported_checkout(self):
        for flags in ([], ["--commit", self.pin], ["--branch", "preview"], ["--local"]):
            self.assertNotEqual(self.invoke("--local", *flags).returncode, 0)
        self.script = Path(shutil.copy(self.script, self.repo))
        result = self.invoke("--local", "--yes")
        self.assertIn("lacks local playbook support", result.stderr)
        self.assert_no_changes()

    def test_local_head_and_pack_ignore_dirty_files_and_history(self):
        self.script = Path(shutil.copy(self.script, self.repo))
        for name in ("create-vm.sh", "setup-guest.sh"):
            shutil.copy(ROOT / "bootstrap" / name, self.repo / "bootstrap")
        self.git("add", ".")
        self.git("commit", "-qm", "local support")
        commit = self.git("rev-parse", "HEAD")
        (self.repo / "bootstrap/bootstrap.sh").write_text("exit 66")
        (self.repo / "private.txt").write_text("untracked")
        preview = self.invoke("--local", "--dry-run")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn(commit, preview.stdout)
        self.assertIn("uncommitted", preview.stderr)
        self.assert_no_changes()
        result = self.invoke("--local", "--yes", "--no-cleanup")
        self.assertEqual(result.returncode, 0, result.stderr)
        checkout = Path(re.search(r"Checkout: (.*)", result.stdout)[1])
        self.assertEqual(self.git("-C", str(checkout), "rev-parse", "HEAD"), commit)
        self.assertFalse((checkout / "private.txt").exists())
        self.assertEqual((self.repo / "bootstrap/bootstrap.sh").read_text(), "exit 66")
        bare = self.root / "guest.git"
        self.git("init", "--bare", "-q", str(bare))
        subprocess.run([GIT, "-C", bare, "index-pack", "--stdin"], env=self.env, check=True,
                       input=(checkout / ".git/playbooks.pack").read_bytes(), capture_output=True)
        self.assertEqual(self.git("-C", str(bare), "cat-file", "-t", commit), "commit")
        self.assertNotEqual(subprocess.run([GIT, "-C", bare, "cat-file", "-e", self.tip],
                                           env=self.env, capture_output=True).returncode, 0)

    def test_install_missing_git(self):
        (self.bin / "git").unlink()
        result = self.invoke("--yes", "--tag", "preview")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("install -y git", self.trace.read_text())
        self.assertEqual(self.trace.read_text().count("bootstrap --quiet"), 1)

    def test_apt_failure(self):
        (self.bin / "git").unlink()
        result = self.invoke("--yes", APT_FAIL="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Package_Repositories", result.stderr)
        self.assertNotIn("fetch", self.trace.read_text())

    def test_missing_ref(self):
        result = self.invoke("--yes", "--branch", "absent")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refs/heads/absent", result.stderr)
        self.assertNotIn("bootstrap --", self.trace.read_text())
        self.assertFalse(Path(re.search(r"Checkout: (.*)", result.stdout)[1]).exists())

    def test_missing_bootstrap(self):
        (self.repo / "bootstrap/bootstrap.sh").unlink()
        self.git("commit", "-qam", "missing bootstrap")
        result = self.invoke("--yes", "--branch", "preview")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Bootstrap script missing", result.stderr)
        self.assertNotIn("bootstrap --", self.trace.read_text())

    def test_late_collision(self):
        result = self.invoke("--yes", LATE_OCCUPIED="100")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("fetch", self.trace.read_text())
        self.assertNotIn("bootstrap --", self.trace.read_text())

    def test_bootstrap_failure(self):
        result = self.invoke("--yes", BOOT_STATUS="37")
        self.assertEqual(result.returncode, 37, result.stderr)
        self.assertNotIn("bootstrap completed", result.stdout)
        self.assertFalse(Path(re.search(r"Checkout: (.*)", result.stdout)[1]).exists())


if __name__ == "__main__":
    unittest.main()
