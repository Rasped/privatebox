"""Check the generated OPNsense Referer rule with Ansible and a loopback Caddy."""
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]


def free_ports():
    with socket.socket() as front, socket.socket() as back:
        front.bind(("127.0.0.1", 0))
        back.bind(("127.0.0.1", 0))
        return front.getsockname()[1], back.getsockname()[1]


def render(work, env):
    playbook = ROOT / "ansible/playbooks/services/ddns-5-configure-caddy-letsencrypt.yml"
    tasks = yaml.safe_load(playbook.read_text())[0]["tasks"]
    content = next(t["copy"]["content"] for t in tasks if t["name"] == "Generate custom domains Caddyfile snippet")
    # Render only the template, without running any deployment tasks.
    (work / "snippet.j2").write_text(content)
    play = {
        "hosts": "localhost",
        "gather_facts": False,
        "vars": {
            "dns_provider": "desec",
            "ddns_domain": "my-lab.example.test",
            "discovered_services": [
                {"name": name, "protocol": "https", "target": target}
                for name, target in [("opnsense", "10.10.20.1"), ("proxmox", "10.10.20.20:8006")]
            ],
        },
        "tasks": [{"template": {"src": "snippet.j2", "dest": str(work / "snippet")}}],
    }
    (work / "render.json").write_text(json.dumps([play]))
    result = subprocess.run(
        ["ansible-playbook", "-i", "localhost,", "-c", "local", "render.json"],
        cwd=work, env=env, capture_output=True, text=True, timeout=30,
    )
    if result.returncode:
        raise RuntimeError(result.stdout + result.stderr)
    return (work / "snippet").read_text()


class CaddyTests(unittest.TestCase):
    def test_custom_domain_referer(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = Path(tmp.name).resolve()
        env = dict(os.environ, HOME=str(work), XDG_CONFIG_HOME=str(work), XDG_DATA_HOME=str(work),
                   ANSIBLE_LOCAL_TEMP=str(work / "local"), ANSIBLE_REMOTE_TEMP=str(work / "remote"))
        snippet = render(work, env)
        rules = [line.strip() for line in snippet.splitlines() if "header_up Referer" in line]
        self.assertEqual(len(rules), 1)
        rule = rules[0]
        self.assertIn(rule, snippet.split("handle @opnsense {")[1].split("transport http")[0])
        front, back = free_ports()
        # Exercise Caddy's actual header replacement without ACME, DNS or a live firewall.
        config = f"""{{
    admin off
    auto_https off
}}
http://127.0.0.1:{front} {{
    bind 127.0.0.1
    reverse_proxy 127.0.0.1:{back} {{
        {rule}
    }}
}}
http://127.0.0.1:{back} {{
    bind 127.0.0.1
    respond "{{http.request.header.Referer}}"
}}
"""
        (work / "Caddyfile").write_text(config)
        log = (work / "caddy.log").open("w")
        self.addCleanup(log.close)
        server = subprocess.Popen(["caddy", "run", "--config", "Caddyfile"], cwd=work, env=env,
                                  stdout=log, stderr=subprocess.STDOUT)
        self.addCleanup(server.wait, timeout=5)
        self.addCleanup(server.terminate)
        for _ in range(100):
            if server.poll() is not None:
                self.fail((work / "caddy.log").read_text())
            try:
                with socket.create_connection(("127.0.0.1", front), timeout=1):
                    break
            except ConnectionRefusedError:
                time.sleep(0.05)
        else:
            self.fail("Caddy did not start within five seconds")
        origin = "https://opnsense.my-lab.example.test"
        for referer, expected in [
            (origin, "https://10.10.20.1"),
            (origin + "/login?x=1", "https://10.10.20.1/login?x=1"),
            (origin + ".other.test/", None),
            ("https://opnsenseXmy-lab.example.test/", None),
            ("https://opnsense.my-labXexample.test/", None),
            ("https://proxmox.my-lab.example.test/", None),
            ("http://opnsense.my-lab.example.test/", None),
        ]:
            with self.subTest(referer=referer):
                conn = http.client.HTTPConnection("127.0.0.1", front, timeout=3)
                try:
                    conn.request("GET", "/", headers={"Referer": referer})
                    reply = conn.getresponse()
                    self.assertEqual(reply.status, 200)
                    self.assertEqual(reply.read().decode(), expected or referer)
                finally:
                    conn.close()


if __name__ == "__main__":
    unittest.main()
