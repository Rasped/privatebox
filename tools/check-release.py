"""Check the published Nano download chain against a reviewed local HEAD, without provisioning."""

import argparse
import os
from pathlib import Path
import re
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
RAW = "https://raw.githubusercontent.com/Rasped/privatebox"
ENV = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
ENV.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, env=ENV)


def pin(script, name):
    match = re.search(rf'^readonly {name}="([0-9a-f]{{40}})"$', script, re.MULTILINE)
    if not match:
        raise SystemExit(f"Missing full {name} pin")
    return match[1]


def exercise(script, commands, work, env):
    # Only use reviewed local source. Replace the entry point, so neither the
    # Proxmox preflight nor the Debian system setup can run.
    source, separator, tail = script.rpartition('\nmain "$@"')
    if not separator or tail.strip():
        raise SystemExit("Review the installer entry point before testing downloads")
    subprocess.run(["bash", "-c", source + "\n" + commands], cwd=work, env=env, check=True)


def check(ref, work, authenticated):
    env = ENV.copy()
    wrapper = git("show", "HEAD:quickstart.sh")
    if ref:
        if authenticated:
            downloaded = subprocess.check_output([
                "gh", "api", "-H", "Accept: application/vnd.github.raw+json",
                f"repos/Rasped/privatebox/contents/quickstart.sh?ref={ref}",
            ], timeout=45)
            # Only the checker's Git subprocesses can request GitHub credentials.
            env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="credential.https://github.com.helper",
                       GIT_CONFIG_VALUE_0="!gh auth git-credential")
        else:
            downloaded = subprocess.check_output(["curl", "-q", "-gfsSL", "--proto", "=https",
                                                  "--max-time", "45", f"{RAW}/{ref}/quickstart.sh"])
        if downloaded != wrapper:
            raise SystemExit("Published Quickstart differs from local HEAD")
    installer = pin(wrapper.decode(), "DEFAULT_COMMIT")
    setup = git("show", f"{installer}:bootstrap/setup-guest.sh").decode()
    playbooks = pin(setup, "PLAYBOOK_COMMIT")
    git("merge-base", "--is-ancestor", playbooks, installer)
    git("merge-base", "--is-ancestor", installer, "HEAD")
    git("diff", "--exit-code", "--stat", installer, "HEAD", "--", "bootstrap", ":(exclude)bootstrap/README.md")
    git("diff", "--exit-code", "--stat", playbooks, "HEAD", "--", "ansible",
        "tools/*.py", "tools/validate-dns-stack.sh", ":(exclude)tools/lab", ":(exclude)tools/check-release.py")
    if not ref:
        # Keep both production fetch commands, directing only their Git transport
        # to a local repository. No local rewrite is enabled in published mode.
        key = f"url.{ROOT.as_uri()}.insteadOf"
        url = "https://github.com/Rasped/privatebox"
        env.update(GIT_CONFIG_COUNT="2", GIT_ALLOW_PROTOCOL="file",
                   GIT_CONFIG_KEY_0=key, GIT_CONFIG_VALUE_0=url,
                   GIT_CONFIG_KEY_1=key, GIT_CONFIG_VALUE_1=url + ".git")

    exercise(wrapper.decode(), '''
logger() { :; }
parse_args
download_repository
bash "$checkout/bootstrap/validate-files.sh"
''', work, env)
    exercise(setup, '''
progress() { echo "$1"; }
chown() { :; }
stage_playbooks "$PWD"
sed "s|file:///playbooks.git|file://$PWD/playbooks.git|" playbooks.gitconfig > gitconfig
GIT_CONFIG_NOSYSTEM=0 GIT_CONFIG_SYSTEM="$PWD/gitconfig" GIT_ALLOW_PROTOCOL=file \\
    git clone --quiet --depth=1 -b main "$PRIVATEBOX_GIT_URL" checkout
[[ $(git -C checkout rev-parse HEAD) == "$PLAYBOOK_COMMIT" ]]
''', work, env)
    mode = "authenticated" if authenticated else "anonymous" if ref else "local"
    print(f"Verified {mode} Quickstart {ref or 'HEAD'} -> {installer} -> {playbooks}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--published", metavar="REF", help="Download Quickstart and both commits from GitHub")
    parser.add_argument("--authenticated", action="store_true", help="Check private GitHub refs via gh on this workstation")
    args = parser.parse_args()
    if args.authenticated and not args.published:
        parser.error("--authenticated requires --published REF")
    with tempfile.TemporaryDirectory() as directory:
        try:
            check(args.published, Path(directory), args.authenticated)
        except subprocess.CalledProcessError as error:
            raise SystemExit(f"Release check failed in {error.cmd[0]} (exit {error.returncode}).") from None
