"""Read only task metadata from the management VM through its QEMU agent."""

import json
from pathlib import Path
import socket
import subprocess
import sys

QUERY = """import sqlite3, json
db = sqlite3.connect('file:/opt/semaphore/data/database.sqlite?mode=ro', uri=True)
print(json.dumps(db.execute('SELECT id, status, commit_hash FROM task ORDER BY id').fetchall()))
"""

NANO_QUERY = """import sqlite3, json
db = sqlite3.connect('file:/opt/semaphore/data/database.sqlite?mode=ro', uri=True)
print(json.dumps({
    "jobs": [row[0] for row in db.execute(
        'SELECT p.name FROM task t JOIN project__template p ON t.template_id=p.id ORDER BY t.id')],
    "api": db.execute("SELECT COUNT(*) FROM project__environment WHERE name='privatebox-env-opnsense'").fetchone()[0],
    "ssh": db.execute("SELECT COUNT(*) FROM access_key WHERE name='privatebox-opnsense'").fetchone()[0]
}))
"""

NANO_JOBS = [
    "Generate Templates", "Orchestrate Services",
    "Portainer 1: Deploy Container Management UI", "AdGuard 1: Deploy Container Service",
    "OPNsense 1: Configure Secure Access", "OPNsense 2: Configure Semaphore Integration",
    "OPNsense 3: Apply Post-Configuration", "Generate Templates",
    "Homer 1: Deploy Dashboard Service", "Caddy 1: Deploy Reverse Proxy Service",
]


def check_nano(data):
    if data["jobs"] != NANO_JOBS:
        sys.exit("Unexpected or incomplete Nano service sequence")
    if data["api"] != 1 or data["ssh"] != 0:
        sys.exit("Expected one firewall API environment and no firewall SSH key in Semaphore")
    print("Nano jobs and API-only Semaphore handoff verified.")


def check_tasks(rows, revision):
    if not rows:
        sys.exit("No Semaphore tasks ran")
    for task, status, commit in rows:
        print("Task", task, status, commit)
    if any(commit != revision for _, _, commit in rows):
        sys.exit("Unexpected or missing playbook revision")
    print("All recorded tasks used the local snapshot.")
    if any(status != "success" for _, status, _ in rows):
        sys.exit("Some tasks did not succeed")


def read_guest(query):
    result = json.loads(subprocess.check_output(
        ["qm", "guest", "exec", "9000", "--", "python3", "-c", query], timeout=40))
    if result.get("exitcode") != 0:
        sys.exit("Cannot read Semaphore task history")
    return json.loads(result["out-data"])


def main():
    if socket.gethostname().split(".")[0] != "pbxlab":
        sys.exit("Wrong lab host")
    check_tasks(read_guest(QUERY), sys.argv[1])
    if Path("/root/test-src/bootstrap/lib/opnsense_nano.py").is_file():
        state = Path("/etc/privatebox/opnsense")
        if (state / "bootstrap").exists() or not (state / "trusted").is_file():
            sys.exit("Nano SSH credential handoff incomplete")
        if not Path("/var/log/privatebox/opnsense-100.deployed").is_file():
            sys.exit("Missing Nano deployment marker")
        check_nano(read_guest(NANO_QUERY))


if __name__ == "__main__":
    main()
