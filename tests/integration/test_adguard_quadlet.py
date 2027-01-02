"""Render the production Quadlet and check upgrade and repeat-deployment behavior offline."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]


class AdGuardTests(unittest.TestCase):
    def test_quadlet_upgrade(self):
        playbook = ROOT / "ansible/playbooks/services/adguard-deploy.yml"
        play = yaml.safe_load(playbook.read_text())[0]
        tasks = [task for block in play["tasks"] for task in block.get("block", [])]
        deploy = next(t for t in tasks if t.get("register") == "quadlet_deployed")
        service = next(t for t in tasks if t.get("register") == "service_start")
        state = service["systemd"]["state"]
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory).resolve()
            target = work / "adguard.container"
            # Render only the real template locally, without running any service tasks.
            src = (playbook.parent / deploy["template"]["src"]).resolve()
            render = {"template": {"src": str(src), "dest": str(target)}, "register": deploy["register"]}
            checks = []
            for expected in ("restarted", "started"):
                checks.extend([render, {
                    "assert": {"that": [f"service_state == '{expected}'"]},
                    "vars": {"service_state": state},
                }])
            values = dict(play["vars"], ansible_default_ipv4={"address": "192.0.2.1"})
            spec = {"hosts": "localhost", "gather_facts": False, "vars": values, "tasks": checks}
            (work / "render.json").write_text(json.dumps([spec]))
            env = dict(os.environ, HOME=str(work), ANSIBLE_LOCAL_TEMP=str(work / "local"),
                       ANSIBLE_REMOTE_TEMP=str(work / "remote"))
            result = subprocess.run(
                ["ansible-playbook", "-i", "localhost,", "-c", "local", "render.json"],
                cwd=work, env=env, text=True, capture_output=True, timeout=40,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            container = target.read_text().split("[Container]", 1)[1].split("[Service]", 1)[0]
            self.assertEqual([v for v in container.splitlines() if v.startswith("RunInit=")], ["RunInit=true"])
            self.assertIn("HealthCmd=", container)


if __name__ == "__main__":
    unittest.main()
