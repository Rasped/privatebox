"""Offline checks for trial job selection and image references."""
from pathlib import Path
import unittest

from jinja2 import Environment, StrictUndefined
import yaml

ROOT = Path(__file__).resolve().parents[2] / "ansible"


class TrialDefaults(unittest.TestCase):
    def test_legacy_migration_excluded_from_semaphore(self):
        playbook = ROOT / "playbooks/infrastructure/proxmox-go-live.yml"
        self.assertIs(yaml.safe_load(playbook.read_text())[0]["vars"]["semaphore_exclude"], True)

    def test_default_digests_and_explicit_tags(self):
        jinja = Environment(undefined=StrictUndefined)
        for service in ("adguard", "portainer", "homer"):
            play = ROOT / f"playbooks/services/{service}-deploy.yml"
            unit = ROOT / f"files/quadlet/{service}.container.j2"
            values = yaml.safe_load(play.read_text())[0]["vars"]
            line = next(row for row in unit.read_text().splitlines() if row.startswith("Image="))
            template = jinja.from_string(line)
            base = "docker.io/" + values[f"{service}_image"]
            with self.subTest(service=service):
                image = template.render(values).removeprefix("Image=")
                self.assertTrue(image.startswith(base + "@sha256:"))
                self.assertRegex(image.split("@")[1], r"^sha256:[0-9a-f]{64}$")
                if service == "homer":
                    pull = next(t["command"] for t in yaml.safe_load(play.read_text())[0]["tasks"]
                                if t.get("register") == "pull_result")
                    self.assertEqual(jinja.from_string(pull).render(values), "podman pull " + image)
                values[f"{service}_version"] = "trial"
                self.assertEqual(template.render(values), "Image=" + base + ":trial")


if __name__ == "__main__":
    unittest.main()
