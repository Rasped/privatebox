"""Exercise the local Semaphore source offline without modifying the checkout."""

import contextlib
import io
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest

from tools.lab import run, verify


class LabTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name).resolve()

    def test_snapshot_uses_working_copy(self):
        source = self.work / "source"
        source.mkdir()
        run.git(source, "init", "-q")
        play = source / "ansible/playbooks/services/test.yml"
        play.parent.mkdir(parents=True)
        play.write_text("indexed")
        (source / "tools").mkdir()
        (source / "tools/generate-templates.py").touch()
        (source / "ansible/backup.xml").touch()
        run.git(source, "add", ".")
        play.write_text("local edits")
        (play.parent / "untracked.yml").touch()
        run.snapshot(source, self.work)
        tree = self.work / "playbooks"
        self.assertEqual((tree / play.relative_to(source)).read_text(), "local edits")
        self.assertFalse((tree / "ansible/backup.xml").exists())
        self.assertFalse((tree / "ansible/playbooks/services/untracked.yml").exists())
        self.assertEqual(run.git(source, "show", ":ansible/playbooks/services/test.yml"), b"indexed")

    def test_shallow_clone_from_installer(self):
        original = (run.ROOT / "bootstrap/setup-guest.sh").read_bytes()
        archive, commit = run.build(run.ROOT, self.work)
        self.assertEqual((run.ROOT / "bootstrap/setup-guest.sh").read_bytes(), original)
        with tarfile.open(archive) as stream:
            script = stream.extractfile("./bootstrap/setup-guest.sh").read().decode()
        self.assertNotIn("https://github.com/Rasped/privatebox.git", script)
        self.assertIn(":/playbooks.git:ro,Z", script)
        self.assertIn(":/etc/gitconfig:ro,Z", script)
        # Execute only the staging functions, with guest ownership simulated.
        fixture = script.split('main "$@"')[0] + """
progress() { :; }
chown() { :; }
WORK=$PWD
stage_playbooks "$PWD"
"""
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="file")
        subprocess.run(["bash", "-e"], input=fixture, text=True, env=env, check=True,
                       capture_output=True, cwd=self.work)
        config = self.work / "playbooks.gitconfig"
        config.write_text(config.read_text().replace("file:///playbooks.git", (self.work / "playbooks.git").as_uri()))
        env["GIT_CONFIG_SYSTEM"] = str(config)
        self.assertIn("allow = never", config.read_text())
        checkout = self.work / "clone"
        subprocess.run(["git", "clone", "--depth=1", "-b", "main", run.LAB_URL, checkout],
                       env=env, check=True, capture_output=True)
        self.assertEqual(run.git(checkout, "rev-parse", "HEAD").decode().strip(), commit)
        for name in ("ansible/playbooks/services/portainer-deploy.yml",
                     "ansible/files/quadlet/portainer.container.j2", "tools/orchestrate-services.py"):
            self.assertEqual((checkout / name).read_bytes(), (run.ROOT / name).read_bytes())

    def test_rejects_symlink_and_changed_installer(self):
        (self.work / "link").symlink_to(__file__)
        with self.assertRaises(ValueError):
            run.copy_input(self.work, "link", self.work / "out")
        with self.assertRaises(ValueError):
            run.lab_setup("unrecognized setup", b"", "a" * 40)

    def test_nano_requires_full_sequence_and_api_only(self):
        data = dict(jobs=verify.NANO_JOBS, api=1, ssh=0)
        with contextlib.redirect_stdout(io.StringIO()):
            verify.check_nano(data)
            for change in (dict(jobs=verify.NANO_JOBS[:-1]), dict(api=0), dict(ssh=1)):
                with self.assertRaises(SystemExit):
                    verify.check_nano(dict(data, **change))

    def test_must_match_every_task(self):
        revision = "a" * 40
        passed = (1, "success", revision)
        with contextlib.redirect_stdout(io.StringIO()):
            verify.check_tasks([passed], revision)
            for rows in ([], [passed, (2, "success", None)], [passed, (2, "success", "b" * 40)],
                         [passed, (2, "error", revision)], [(1, "running", revision)]):
                with self.subTest(rows=rows), self.assertRaises(SystemExit):
                    verify.check_tasks(rows, revision)


if __name__ == "__main__":
    unittest.main()
