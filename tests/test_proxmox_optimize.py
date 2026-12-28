"""Run the real optimizer against an isolated, stateful Proxmox CLI fixture."""

import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SOURCE = Path(__file__).resolve().parents[1] / "bootstrap"
BASH = shutil.which("bash")
ENTERPRISE = "pve-enterprise"
COMMUNITY = "pve-no-subscription"


def repo(channel, enabled=True, suite="trixie"):
    host = "enterprise.proxmox.com" if channel == ENTERPRISE else "download.proxmox.com"
    return {
        "Enabled": enabled, "Types": ["deb"], "Suites": [suite],
        "URIs": [f"https://{host}/debian/pve"], "Components": [channel],
    }


# Every write must use the current digest. Keep multiple stanzas in one file
# so editing the wrong repository index is observable.
PVE = """
import json, os, sys
from pathlib import Path
path = Path("state.json")
data = json.loads(path.read_text())
verb, api, *args = sys.argv[1:]
assert api.startswith("/nodes/") and api.endswith("/apt/repositories")
if verb == "get":
    assert args == ["--output-format", "json"]
    print(json.dumps(data))
    sys.exit(0)
with open("calls", "a") as log:
    print(verb, *args, file=log)
options = dict(zip(args[::2], args[1::2]))
if options["--digest"] != data["digest"]:
    sys.exit(17)
if verb == "set":
    assert options["--handle"] == "no-subscription"
    data["files"].append({
        "path": "/etc/apt/sources.list.d/proxmox.sources",
        "repositories": [json.loads(os.environ["COMMUNITY"])],
    })
elif verb == "create":
    if os.getenv("FAIL_DISABLE") and options["--enabled"] == "0" and options["--index"] == "1":
        sys.exit(21)
    f = next(f for f in data["files"] if f["path"] == options["--path"])
    f["repositories"][int(options["--index"])]["Enabled"] = bool(int(options["--enabled"]))
else:
    sys.exit(3)
data["digest"] = str(int(data["digest"]) + 1)
path.write_text(json.dumps(data))
"""
APT = """
import json, os, sys
from pathlib import Path
assert sys.argv[-1] == "update" and "--error-on=any" in sys.argv
with open("calls", "a") as log:
    print("refresh", file=log)
if os.getenv("EXTERNAL_EDIT"):
    path = Path("state.json")
    data = json.loads(path.read_text())
    data["digest"] = "999"
    path.write_text(json.dumps(data))
sys.exit(int(os.getenv("APT_STATUS", "0")))
"""


class OptimizerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.bin = self.root / "bin"
        for directory in ("bin", "etc/pve", "etc/apt/apt.conf.d", "run", "lib"):
            (self.root / directory).mkdir(parents=True, exist_ok=True)
        self.release = self.root / "etc/os-release"
        self.release.write_text('VERSION_CODENAME="trixie"\n')
        self.lock = self.root / "run/privatebox-proxmox-optimize.lock"
        self.calls = self.root / "calls"
        self.calls.touch()
        self.state = self.root / "state.json"
        self.original = {
            "digest": "1", "errors": [], "files": [
                {"path": "/etc/apt/sources.list.d/multi.sources", "repositories": [
                    repo("main"), repo(ENTERPRISE), repo("enterprise"), repo("third-party"),
                ]},
            ]
        }
        self.save()
        self.script = self.root / "optimize.sh"
        shutil.copyfile(SOURCE / "proxmox-optimize.sh", self.script)
        helper = (SOURCE / "lib/pve_repositories.py").read_text()
        helper = helper.replace("os.geteuid()", "0")
        helper = helper.replace('Path("/etc")', f'Path("{self.root}/etc")')
        helper = helper.replace('Path("/run/', f'Path("{self.root}/run/')
        (self.root / "lib/pve_repositories.py").write_text(helper)
        for cmd in ("cat", "dirname"):
            (self.bin / cmd).symlink_to(shutil.which(cmd))
        (self.bin / "python3").symlink_to(sys.executable)
        self.stub("pveversion", 'import os; print(os.environ["VERSION"])')
        self.stub("pvesh", PVE)
        self.stub("apt-get", APT)
        for cmd in ("systemctl", "apt", "sed", "rm"):
            self.stub(cmd, 'open("unexpected", "w").close(); raise SystemExit(1)')

    def stub(self, name, body):
        path = self.bin / name
        path.write_text(f"#!{sys.executable}\n{body}\n")
        path.chmod(0o755)

    def save(self):
        self.state.write_text(json.dumps(self.original))

    def current(self):
        return json.loads(self.state.read_text())

    def invoke(self, *args, **env):
        environment = dict(PATH=str(self.bin), HOME=str(self.root),
                           VERSION="pve-manager/9.3.1/abc", COMMUNITY=json.dumps(repo(COMMUNITY)))
        result = subprocess.run(
            [BASH, str(self.script), *args], env=dict(environment, **env), cwd=self.root,
            capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL,
        )
        self.assertFalse((self.root / "unexpected").exists())
        return result

    def test_preview_default_and_switch(self):
        for args in ([], ["--dry-run"], ["--no-subscription", "--dry-run"]):
            result = self.invoke(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Dry run complete", result.stdout)
        self.assertIn("Disable pve-enterprise", result.stdout)
        self.assertFalse(self.lock.exists())
        self.assertEqual(self.current(), self.original)
        self.assertEqual(self.calls.read_text(), "")

    def test_invalid_args_and_versions(self):
        for args in (["--unknown"], ["--dry-run", "--apply"]):
            self.assertEqual(self.invoke(*args).returncode, 2)
        for version in ("pve-manager/8.4/abc", "unknown", "pve-manager/10.0.0/abc"):
            self.assertNotEqual(self.invoke("--apply", VERSION=version).returncode, 0)
        self.release.write_text("VERSION_CODENAME=bookworm\n")
        self.assertNotEqual(self.invoke("--apply").returncode, 0)
        self.assertEqual(self.calls.read_text(), "")

    def test_cluster_inspection_only(self):
        (self.root / "etc/pve/corosync.conf").touch()
        self.assertEqual(self.invoke("--dry-run").returncode, 0)
        self.assertNotEqual(self.invoke("--apply").returncode, 0)
        self.assertFalse(self.lock.exists())
        self.assertEqual(self.calls.read_text(), "")

    def test_concurrent_apply(self):
        with self.lock.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertNotEqual(self.invoke("--apply").returncode, 0)
        self.assertEqual(self.calls.read_text(), "")

    def test_existing_subscription_preserved(self):
        hook = self.root / "etc/apt/apt.conf.d/no-nag-script"
        hook.write_text("legacy")
        result = self.invoke("--apply", VERSION="pve-manager/9.0.8/abc")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("patch hook", result.stderr)
        self.assertEqual(hook.read_text(), "legacy")
        self.assertEqual(self.current(), self.original)
        self.assertEqual(self.calls.read_text(), "refresh\n")

    def test_new_channel_idempotent(self):
        result = self.invoke("--apply", "--no-subscription")
        self.assertEqual(result.returncode, 0, result.stderr)
        first = self.current()
        expected = self.original["files"][0]
        expected["repositories"][1]["Enabled"] = False
        self.assertEqual(first["files"][0], expected)
        self.assertEqual(first["files"][1]["repositories"], [repo(COMMUNITY)])
        self.assertEqual(self.invoke("--apply", "--no-subscription").returncode, 0)
        self.assertEqual(self.current(), first)
        self.assertEqual(self.calls.read_text().count("refresh"), 2)
        self.assertEqual(self.calls.read_text().count("set --handle"), 1)

    def test_reuse_disabled_entry_and_rollback(self):
        self.original["files"][0]["repositories"].append(repo(COMMUNITY, False))
        self.save()
        result = self.invoke("--apply", "--no-subscription", APT_STATUS="100")
        self.assertEqual(result.returncode, 100, result.stderr)
        self.assertNotIn("set --handle", self.calls.read_text())
        self.assertEqual(self.current()["files"], self.original["files"])

    def test_partial_change_rollback(self):
        result = self.invoke("--apply", "--no-subscription", FAIL_DISABLE="1")
        self.assertEqual(result.returncode, 21, result.stderr)
        self.assertNotIn("refresh", self.calls.read_text())
        self.assertEqual(self.current()["files"][0], self.original["files"][0])
        self.assertEqual(self.current()["files"][1]["repositories"], [repo(COMMUNITY, False)])

    def test_concurrent_edit_not_overwritten(self):
        result = self.invoke("--apply", "--no-subscription", EXTERNAL_EDIT="1", APT_STATUS="100")
        self.assertEqual(result.returncode, 100, result.stderr)
        self.assertIn("Rollback stopped", result.stderr)
        self.assertEqual(self.current()["digest"], "999")

    def test_bad_inventory(self):
        self.original["errors"] = [{"path": "broken.sources"}]
        self.save()
        self.assertNotEqual(self.invoke("--apply").returncode, 0)
        self.state.write_text("invalid json")
        self.assertNotEqual(self.invoke("--apply").returncode, 0)
        self.assertEqual(self.calls.read_text(), "")

    def test_ambiguous_channel_or_wrong_suite(self):
        entries = self.original["files"][0]["repositories"]
        for extra in (repo(ENTERPRISE), repo("pve-test"), repo(COMMUNITY, suite="bookworm")):
            entries.append(extra)
            self.save()
            self.assertNotEqual(self.invoke("--apply", "--no-subscription").returncode, 0)
            entries.pop()
        self.assertEqual(self.calls.read_text(), "")

    def test_custom_source_is_not_switched(self):
        entry = self.original["files"][0]["repositories"][1]
        entry["URIs"] = ["https://mirror.invalid/debian/pve"]
        self.save()
        self.assertNotEqual(self.invoke("--apply", "--no-subscription").returncode, 0)
        self.assertEqual(self.calls.read_text(), "")


if __name__ == "__main__":
    unittest.main()
