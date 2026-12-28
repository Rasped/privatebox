"""Run working-tree playbooks in the disposable PrivateBox lab, without a push."""

import argparse
import base64
import hashlib
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[2]
INSTALLER = (
    "quickstart.sh",
    *(f"bootstrap/{name}.sh" for name in (
        "bootstrap", "prepare-host", "proxmox-optimize", "deploy-opnsense",
        "create-vm", "setup-guest", "verify-install", "validate-files",
    )),
    "bootstrap/lib/password-generator.sh", "bootstrap/lib/phonetic-words.txt",
    "bootstrap/lib/pve_repositories.py", "bootstrap/lib/semaphore-api.sh",
    "bootstrap/lib/opnsense_nano.py", "ansible/files/opnsense/create-apikey.php",
)
# Limit the Git export to runtime inputs. No worktree metadata or firewall backups.
PLAYBOOKS = (
    "ansible/playbooks/*.yml", "ansible/files/*.j2", "ansible/scripts/*.sh",
    "ansible/templates/*.j2", "ansible/templates/*.yml", "ansible/templates/*.png",
    "ansible/files/opnsense/create-apikey.php", "tools/generate-templates.py",
    "tools/orchestrate-*.py", "tools/validate-dns-stack.sh",
)
LAB_URL = "https://privatebox.invalid/playbooks.git"


def copy_input(root, name, dest):
    src = root / name
    if not src.is_file() or src.resolve() != src or not src.is_relative_to(root):
        raise ValueError(f"Expected a regular checkout file: {name}")
    (dest / name).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(src, dest / name)


def git(directory, *args):
    # A caller's alternate index or worktree must never receive fixture commits.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.check_output(["git", "-C", directory, *args], env=env)


def snapshot(root, dest):
    repo = dest / "playbooks"
    repo.mkdir()
    names = git(root, "ls-files", "-z", "--", *PLAYBOOKS).decode().split("\0")
    for name in filter(None, names):
        copy_input(root, name, repo)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-f", "--", "ansible", "tools")
    git(repo, "-c", "user.name=PrivateBox Lab", "-c", "user.email=lab@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-qm", "Local playbook snapshot")
    commit = git(repo, "rev-parse", "HEAD").decode().strip()
    git(repo, "bundle", "create", str(dest / "playbooks.bundle"), "refs/heads/main")
    return commit


def lab_setup(script, bundle, commit):
    # Substitute only the source in the disposable installer. Exercise the
    # production commit check, read-only mounts and container Git rewrite.
    payload = base64.encodebytes(bundle).decode()
    setup = f"""fetch_playbooks() {{
    base64 -d > "$WORK/playbooks.bundle" <<'LAB_BUNDLE'
{payload}LAB_BUNDLE
    git -C "$1" fetch --no-tags "$WORK/playbooks.bundle" refs/heads/main
}}"""
    for pattern, replacement in (
        (r'^readonly PLAYBOOK_COMMIT="[0-9a-f]{40}"$', f'readonly PLAYBOOK_COMMIT="{commit}"'),
        (r'^readonly PLAYBOOK_SOURCE="https://github\.com/Rasped/privatebox\.git"$', ''),
        (r'^fetch_playbooks\(\) \{[^}]*^}', setup),
    ):
        script, count = re.subn(pattern, lambda _: replacement, script, flags=re.MULTILINE)
        if count != 1:
            raise ValueError(f"Review the lab adapter for {pattern!r}")
    return script.replace('    insteadOf = $PRIVATEBOX_GIT_URL\n', """    insteadOf = $PRIVATEBOX_GIT_URL
[protocol]
    allow = never
[protocol "file"]
    allow = always
""")


def build(root, dest):
    revision = snapshot(root, dest)
    stage = dest / "installer"
    for name in INSTALLER:
        copy_input(root, name, stage)
    setup = stage / "bootstrap/setup-guest.sh"
    setup.write_text(lab_setup(setup.read_text(), (dest / "playbooks.bundle").read_bytes(), revision))
    subprocess.run(["bash", "-n", setup], check=True)
    (stage / "playbooks.commit").write_text(revision + "\n")
    shutil.copy(Path(__file__).with_name("install.sh"), stage / "lab-install.sh")
    archive = dest / "installer.tar"
    with tarfile.open(archive, "w") as stream:
        stream.add(stage, arcname=".")
    return archive, revision


def ssh(host, command, stream=subprocess.DEVNULL):
    return subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                           "--", host, "set -eu; cd /var/lib/privatebox-testlab; " + command],
                          stdin=stream).returncode


def verify(host, revision):
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("Expected the complete playbook commit ID")
    with Path(__file__).with_name("verify.py").open("rb") as check:
        return ssh(host, f"exec ./labctl exec 'python3 - {revision}'", check)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", help="SSH destination of the physical lab host")
    parser.add_argument("--verify", metavar="COMMIT", help="Only check Semaphore task results")
    args = parser.parse_args()
    if args.verify is not None:
        raise SystemExit(verify(args.host, args.verify))
    with tempfile.TemporaryDirectory() as work:
        archive, revision = build(ROOT, Path(work).resolve())
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        print(f"Expected Semaphore playbook commit {revision}", flush=True)
        guest = f"""set -eu
test "$(hostname -s)" = pbxlab
test "$(systemd-detect-virt)" = kvm
umask 077
mkdir /root/test-src
cd /root/test-src
cat > /root/installer.tar
echo '{digest}  /root/installer.tar' | sha256sum -c -
tar --no-same-owner -xf /root/installer.tar
exec bash lab-install.sh"""
        remote = "./labctl preflight </dev/null; exec ./labctl exec " + shlex.quote(guest)
        with archive.open("rb") as stream:
            status = ssh(args.host, remote, stream)
        if status:
            print("Lab installation failed. Inspect the guest logs before resetting.", flush=True)
            raise SystemExit(status)
        raise SystemExit(verify(args.host, revision))


if __name__ == "__main__":
    main()
