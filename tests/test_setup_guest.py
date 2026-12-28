"""Run guest setup in a disposable tree without packages, containers or network access."""

import base64
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1] / "bootstrap"
BASH = shutil.which("bash")
STAT = shutil.which("gstat") or shutil.which("stat")
INSTALL = shutil.which("ginstall") or shutil.which("install")
KEYS = [base64.b64encode(bytes([i]) * 32).decode() for i in range(1, 4)]
SETTINGS = r"""VM_USERNAME=debian
STATIC_IP=10.10.20.10
GATEWAY=10.10.20.1
NETMASK=24
ADMIN_PASSWORD=fixture-admin
SERVICES_PASSWORD=fixture-services\*+1
PROXMOX_TOKEN_ID=automation@pve\!ansible
PROXMOX_TOKEN_SECRET=fixture-pve
PROXMOX_API_HOST=10.10.20.20
PROXMOX_NODE=pve
"""
SECRETS = ("fixture-admin", "fixture-services", "fixture-pve", "fixture-session", "fixture-token", *KEYS)


class GuestTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.bin = self.root / "bin"
        self.trace = self.root / "trace"
        self.log = self.root / "var/log/privatebox-guest-setup.log"
        self.marker = self.root / "etc/privatebox-install-complete"
        self.inputs = self.root / "etc/privatebox/config.env"
        self.certs = self.inputs.parent / "certs"
        self.credentials = self.root / "root/.credentials"
        self.key = self.credentials / "proxmox_ssh_key"
        self.library = self.root / "usr/local/lib/semaphore-api.sh"
        self.base = self.root / "opt/semaphore"
        self.unit = self.root / "etc/containers/systemd/semaphore.container"
        self.state = self.base / "config/config.json"
        for directory in (self.bin, self.log.parent, self.certs, self.credentials, self.library.parent,
                          self.root / "home/debian", self.root / "run/systemd/system"):
            directory.mkdir(parents=True)
        self.trace.touch()
        (self.root / "etc/os-release").write_text("VERSION_CODENAME=trixie\n")
        (self.root / "etc/privatebox-proxmox-host").write_text("10.10.20.20\n")
        self.inputs.write_text(SETTINGS)
        self.key.write_text("test-only key")
        self.library.write_text("""
            generate_vm_ssh_key_pair() {
                echo generate >> "$TRACE"
                [[ "$FAIL" != generate ]] || return 1
                echo test-key > "$CREDENTIALS/semaphore_vm_key"
            }
            create_default_projects() {
                echo projects >> "$TRACE"
                [[ "$SERVICES_PASSWORD" == 'fixture-services*+1' && "$ADMIN_PASSWORD" == fixture-admin &&
                   "$PROXMOX_TOKEN_ID" == 'automation@pve!ansible' && "$PRIVATEBOX_GIT_URL" == *.git ]] || return 1
                [[ "$FAIL" != projects ]] || return 1
                if [[ "$FAIL" != upload ]]; then rm "$CREDENTIALS/proxmox_ssh_key"; fi
                return 0
            }
        """)
        for path in (self.inputs, self.key, self.library):
            path.chmod(0o600)
        subprocess.run(["openssl", "req", "-x509", "-nodes", "-days", "1", "-newkey", "ec",
                        "-pkeyopt", "ec_paramgen_curve:prime256v1", "-subj", "/CN=privatebox.lan",
                        "-keyout", self.certs / "privatebox.key", "-out", self.certs / "privatebox.crt"],
                       check=True, capture_output=True)
        (self.certs / "privatebox.key").chmod(0o400)

        # The pinned revision must remain active even as upstream main moves.
        remote = self.root / "upstream"
        git_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        git_env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        remote.mkdir()

        def git(*args):
            return subprocess.check_output(
                ["git", "-C", remote, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
                env=git_env, text=True).strip()

        git("init", "-q", "-b", "main")
        for version in ("release", "later"):
            (remote / "version").write_text(version)
            git("add", "version")
            git("commit", "-qm", version)
        self.pin = git("rev-parse", "HEAD^")
        script = (SOURCE / "setup-guest.sh").read_text()
        script = re.sub(r'PLAYBOOK_COMMIT="[0-9a-f]{40}"', f'PLAYBOOK_COMMIT="{self.pin}"', script)
        script = script.replace("https://github.com/Rasped/privatebox.git", remote.as_uri())
        # Leave container paths intact. Only guest filesystem locations move.
        script = re.sub(r"/(etc/(?:privatebox|containers|systemd|os-release)|root/|var/log/|usr/local/lib/|home/|run/|opt\b)",
                        lambda m: str(self.root) + m[0], script)
        script = script.replace("$EUID", "0").replace("READY_TIMEOUT=120", "READY_TIMEOUT=4")
        script = script.replace("sleep 2", "SECONDS=$((SECONDS+2))")
        (self.root / "setup-guest.sh").write_text(script)
        config = dict(dialect="sqlite", sqlite={"host": "/var/lib/semaphore/database.sqlite"},
                      cookie_hash=KEYS[0], cookie_encryption=KEYS[1], access_key_encryption=KEYS[2])
        (self.root / "generated.json").write_text(json.dumps(config))
        self.env = {"PATH": str(self.bin), "ROOT": str(self.root), "TRACE": str(self.trace), "HOME": str(self.root)}
        self.env.update(GIT_ALLOW_PROTOCOL="file", GIT_CONFIG_NOSYSTEM="1")
        for cmd in ("awk", "bash", "cat", "chmod", "cp", "cut", "date", "dirname", "git", "grep", "jq", "mkdir",
                    "mktemp", "openssl", "rm", "tail", "tee", "timeout", "touch"):
            (self.bin / cmd).symlink_to(shutil.which(cmd))
        for cmd in ("mv", "head"):
            (self.bin / cmd).symlink_to(shutil.which("g" + cmd) or shutil.which(cmd))
        self.stub("stat", """
            if [[ "$2" == "%u:%a:%h" ]]; then
                printf '1001:'
                exec """ + STAT + """ -c '%a:%h' "$3"
            fi
            exec """ + STAT + ' "$@"')
        self.stub("install", """
            echo "install $*" >> "$TRACE"
            args=()
            while (( $# )); do
                case "$1" in
                    -o|-g) shift 2 ;;
                    *) args+=("$1"); shift ;;
                esac
            done
            exec """ + INSTALL + ' "${args[@]}"')
        self.stub("dpkg", 'echo "${ARCH:-amd64}"')
        self.stub("chown", '[[ "$*" == "-R 1001:0 "*/playbooks.git ]]')
        self.stub("flock", '[[ -z "$LOCKED" ]]')
        self.stub("apt-get", """
            echo "apt $*" >> "$TRACE"
            [[ "$DEBIAN_FRONTEND" == noninteractive && "$FAIL" != apt ]]
        """)
        self.stub("systemctl", """
            echo "systemctl $*" >> "$TRACE"
            case "$*" in
                "start qemu-guest-agent.service") [[ "$FAIL" != agent ]] ;;
                "enable --now podman.socket") [[ "$FAIL" != socket ]] ;;
                "daemon-reload") [[ "$FAIL" != reload ]] ;;
                "start semaphore.service") [[ "$FAIL" != start ]] ;;
                "is-active --quiet semaphore.service") [[ "$FAIL" != inactive ]] ;;
                *) exit 1 ;;
            esac
        """)
        self.stub("podman", r"""
            echo "podman $*" >> "$TRACE"
            [[ -z "$ADMIN_PASSWORD$SERVICES_PASSWORD$PROXMOX_TOKEN_SECRET" ]] || exit 1
            case "$1" in
                build)
                    files=("${!#}"/*)
                    [[ "$FAIL" != build && ${#files[@]} == 1 && ${files[0]} == */Containerfile ]] ;;
                run)
                    [[ "$*" == *"--network=none"* && "$*" == *"--log-driver=none"* &&
                       "$*" == *" /usr/local/bin/semaphore setup -" ]] || exit 1
                    mapfile -t input
                    [[ "${#input[@]}" == 15 && "${input[0]}" == 4 &&
                       "${input[1]}" == /var/lib/semaphore/database.sqlite &&
                       "${input[2]}" == /tmp/semaphore && -z "${input[3]}" &&
                       "${input[*]:4:6}" == "no no no no no no" &&
                       "${input[10]}" == /etc/semaphore && "${input[11]}" == admin &&
                       "${input[14]}" == 'fixture-services*+1' ]] || exit 1
                    echo "${input[14]}" >&2
                    [[ "$FAIL" != setup ]] || exit 1
                    for arg in "$@"; do
                        case "$arg" in
                            *:/etc/semaphore:Z) config=${arg%%:*} ;;
                            *:/var/lib/semaphore:Z) data=${arg%%:*} ;;
                        esac
                    done
                    cp "$ROOT/generated.json" "$config/config.json"
                    if [[ "$FAIL" != nodb ]]; then echo db > "$data/database.sqlite"; fi ;;
                *) exit 1 ;;
            esac
        """)
        self.stub("curl", """
            echo "curl $*" >> "$TRACE"
            [[ "$*" == *"--cacert "*"--resolve privatebox.lan:2443:127.0.0.1"*"--max-time 5"* ]] || exit 1
            if [[ "$FAIL" == timeout ]]; then exit 28; fi
            if [[ "$FAIL" == lost && ! -f "$ROOT/root/.credentials/proxmox_ssh_key" ]]; then exit 7; fi
            if [[ "$FAIL" == delay && ! -e "$ROOT/tried" ]]; then touch "$ROOT/tried"; exit 7; fi
            echo "${HTTP:-200}"
        """)

    def stub(self, name, body):
        path = self.bin / name
        path.write_text(f"#!{BASH}\n{body}\n")
        path.chmod(0o755)

    def invoke(self, *args, **env):
        self.trace.write_text("")
        result = subprocess.run([BASH, "setup-guest.sh", *args], env=dict(self.env, **env), cwd=self.root,
                                capture_output=True, text=True, timeout=15)
        self.commands = self.trace.read_text()
        output = result.stdout + result.stderr + self.commands
        for path in (self.marker, self.log, self.unit):
            if path.exists():
                output += path.read_text()
        for value in SECRETS:
            self.assertNotIn(value, output)
        self.assertNotIn("systemctl stop", self.commands)
        self.assertNotIn("timer", self.commands)
        self.assertFalse(list((self.root / "opt").glob(".privatebox-setup.*")))
        return result

    def test_preview(self):
        result = self.invoke("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("No changes", result.stdout)
        self.assertFalse(self.commands)
        for path in (self.marker, self.log, self.base, self.unit, self.root / "run/privatebox-guest-setup.lock"):
            self.assertFalse(path.exists())

    def test_install(self):
        result = self.invoke(FAIL="delay")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.marker.read_text().splitlines()[-1], "SUCCESS")
        self.assertEqual(self.commands.count("systemctl start semaphore.service"), 1)
        self.assertIn("generate\nprojects", self.commands)
        self.assertIn("openssh-client qemu-guest-agent", self.commands)
        self.assertIn("systemctl start qemu-guest-agent.service", self.commands)
        self.assertEqual(self.commands.count("\ncurl "), 3)
        self.assertIn("install -m 600 -o 1001", self.commands)
        unit = self.unit.read_text()
        self.assertIn("Pull=never", unit)
        self.assertIn("PublishPort=2443:3000", unit)
        self.assertIn("Image=localhost/semaphore-proxmox:2.20.26-1", unit)
        self.assertIn(":/etc/semaphore:ro,Z", unit)
        self.assertIn(":/playbooks.git:ro,Z", unit)
        self.assertIn(":/etc/gitconfig:ro,Z", unit)
        repo = self.base / "playbooks.git"
        self.assertEqual(subprocess.check_output(
            ["git", "-C", repo, "rev-parse", "refs/heads/main"], text=True).strip(), self.pin)
        self.assertEqual(subprocess.check_output(["git", "-C", repo, "show", "main:version"]), b"release")
        self.assertNotIn("PASSWORD", unit)
        recipe = (self.base / "Containerfile").read_text()
        self.assertRegex(recipe, r"FROM docker.io/semaphoreui/semaphore@sha256:[a-f0-9]{64}\n")
        self.assertIn("--require-hashes", recipe)
        self.assertIn("proxmoxer==2.3.0", recipe)
        self.assertNotIn(":latest", recipe + unit)
        config = json.loads(self.state.read_text())
        self.assertEqual(config["access_key_encryption"], KEYS[2])
        self.assertEqual(config["dialect"], "sqlite")
        self.assertTrue(config["tls"]["enabled"])
        self.assertFalse(self.key.exists())
        for path, mode in ((self.marker, 0o644), (self.log, 0o600), (self.state, 0o600),
                           (self.base / "data/database.sqlite", 0o600)):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)
        before = self.state.read_bytes()
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertEqual(before, self.state.read_bytes())
        self.assertFalse(self.commands)

    def test_preflight_guards(self):
        for env in ({"ARCH": "arm64"}, {"LOCKED": "yes"}):
            self.assertNotEqual(self.invoke(**env).returncode, 0)
            self.assertFalse(self.commands)
        self.assertNotEqual(self.invoke("--unknown").returncode, 0)
        self.assertFalse(self.marker.exists())
        self.marker.symlink_to(self.trace)
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertFalse(self.commands)

    def test_existing_database_and_timer_preserved(self):
        db = self.base / "data/database.boltdb"
        db.parent.mkdir(parents=True)
        db.write_text("original")
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertEqual(db.read_text(), "original")
        self.assertFalse(self.commands)
        self.base.rename(self.root / "backup")
        timer = self.root / "etc/systemd/system/semaphore-image-update.timer"
        timer.parent.mkdir(parents=True)
        timer.write_text("original timer")
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertEqual(timer.read_text(), "original timer")
        self.assertFalse(self.commands)

    def test_bad_guest_inputs(self):
        for data in (SETTINGS + 'X=$(touch "$ROOT/executed")\n', SETTINGS + "VM_USERNAME=debian\n",
                     SETTINGS.replace("fixture-pve", ""), SETTINGS.replace("10.10.20.10", "10.10.20.12")):
            self.inputs.write_text(data)
            self.assertNotEqual(self.invoke().returncode, 0)
            self.assertFalse(self.commands)
            self.assert_failure()
        self.assertFalse((self.root / "executed").exists())
        self.inputs.write_text(SETTINGS)
        self.inputs.chmod(0o644)
        self.assertNotEqual(self.invoke().returncode, 0)
        self.inputs.chmod(0o600)
        (self.certs / "privatebox.key").chmod(0o644)
        self.assertNotEqual(self.invoke().returncode, 0)
        (self.certs / "privatebox.key").chmod(0o400)
        self.library.unlink()
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertFalse(self.commands)

    def assert_failure(self):
        self.assertEqual(self.marker.read_text().splitlines()[-1], "ERROR")
        self.assertNotIn("SUCCESS", self.marker.read_text())

    def test_early_failure_never_publishes(self):
        for phase in ("apt", "agent", "socket", "build", "setup", "nodb"):
            with self.subTest(phase=phase):
                self.assertNotEqual(self.invoke(FAIL=phase).returncode, 0)
                self.assert_failure()
                self.assertFalse(self.base.exists())
                self.assertFalse(self.unit.exists())
                self.assertNotIn("start semaphore.service", self.commands)

    def test_unavailable_or_mismatched_playbooks_stop_before_service(self):
        path = self.root / "setup-guest.sh"
        script = path.read_text()
        for change in (script.replace(self.pin, "a" * 40),
                       script.replace('"$PLAYBOOK_SOURCE" "$PLAYBOOK_COMMIT"', '"$PLAYBOOK_SOURCE" main')):
            path.write_text(change)
            self.assertNotEqual(self.invoke().returncode, 0)
            self.assert_failure()
            self.assertFalse(self.base.exists())
            self.assertFalse(self.unit.exists())
            self.assertNotIn("projects", self.commands)

    def test_local_playbooks_survive_without_upstream(self):
        upstream = self.root / "upstream"
        git = ["git", "-C", upstream]
        revision = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        objects = subprocess.check_output([*git, "rev-list", "--objects", "--no-object-names", "--no-walk", revision])
        data = subprocess.check_output([*git, "pack-objects", "--stdout"], input=objects)
        upstream.rename(self.root / "unavailable")
        pack = self.root / "run/privatebox-playbooks.pack"
        self.inputs.write_text(SETTINGS + "LOCAL_PLAYBOOK_COMMIT=" + revision + "\n")
        self.assertNotEqual(self.invoke("--dry-run").returncode, 0)
        pack.write_bytes(data[:-10])
        pack.chmod(0o600)
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertFalse(self.base.exists())
        pack.write_bytes(data)
        self.inputs.write_text(SETTINGS + "LOCAL_PLAYBOOK_COMMIT=" + self.pin + "\n")
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertFalse(self.base.exists())
        self.inputs.write_text(SETTINGS + "LOCAL_PLAYBOOK_COMMIT=" + revision + "\n")
        result = self.invoke(FAIL="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(pack.exists())
        repo = self.base / "playbooks.git"
        self.assertEqual(subprocess.check_output(["git", "-C", repo, "rev-parse", "main"], text=True).strip(), revision)
        self.assertEqual(subprocess.check_output(["git", "-C", repo, "show", "main:version"]), b"later")

    def test_bad_generated_config(self):
        file = self.root / "generated.json"
        config = json.loads(file.read_text())
        for invalid in ({"dialect": "bolt"}, {"cookie_hash": "short"}, {"access_key_encryption": KEYS[0]}):
            file.write_text(json.dumps({**config, **invalid}))
            self.assertNotEqual(self.invoke().returncode, 0)
            self.assert_failure()
            self.assertFalse(self.base.exists())

    def test_service_failures_stop_before_project(self):
        for env in ({"FAIL": "reload"}, {"FAIL": "start"}, {"FAIL": "inactive"},
                    {"FAIL": "timeout"}, {"HTTP": "302"}, {"FAIL": "generate"}):
            with self.subTest(env=env):
                self.assertNotEqual(self.invoke(**env).returncode, 0)
                self.assert_failure()
                self.assertNotIn("\nprojects", self.commands)
                self.assertTrue(self.key.exists())
                self.assertTrue(self.state.exists())
                shutil.rmtree(self.base)
                self.unit.unlink()

    def test_api_and_upload_failures(self):
        for phase in ("projects", "upload", "lost"):
            with self.subTest(phase=phase):
                self.assertNotEqual(self.invoke(FAIL=phase).returncode, 0)
                self.assert_failure()
                self.assertIn("\nprojects", self.commands)
                self.assertEqual(self.key.exists(), phase != "lost")
                shutil.rmtree(self.base)
                self.unit.unlink()
                (self.credentials / "semaphore_vm_key").unlink()

    def test_api_secrets_passed_privately(self):
        # Exercise the actual API helper. The fake transport checks the request
        # body and header, and records only arguments visible to other users.
        self.stub("hostname", "echo 10.10.20.10")
        self.stub("curl", r"""
            echo "curl $*" >> "$TRACE"
            body=$(cat)
            if [[ "$*" == *"/auth/login" ]]; then
                jq -e '.auth == "admin" and .password == "fixture-services*+1"' <<< "$body" >/dev/null || exit 1
                printf 'localhost\tFALSE\t/\tTRUE\t0\tsemaphore\tfixture-session\n'
                exit
            fi
            for arg in "$@"; do
                if [[ "$arg" == @/dev/fd/* ]]; then header=$(cat "${arg#@}"); fi
            done
            [[ "$header" == "Cookie: semaphore=fixture-session" ]] || exit 1
            if [[ "$*" == *"/user/tokens" ]]; then
                printf '{"id":"fixture-token"}\n201'
                exit
            fi
            case "$(jq -r '.name' <<< "$body")" in
                privatebox-env-passwords)
                    jq -e '.secrets[0].secret == "fixture-admin" and .secrets[1].secret == "fixture-services*+1"' <<< "$body" >/dev/null || exit 1 ;;
                privatebox-env-proxmox)
                    jq -e '.secrets[0].secret == "automation@pve!ansible" and .secrets[1].secret == "fixture-pve"' \
                        <<< "$body" >/dev/null || exit 1 ;;
                privatebox-env-semaphore)
                    jq -e '.secrets[0].secret == "fixture-token"' <<< "$body" >/dev/null || exit 1 ;;
                *) exit 1 ;;
            esac
            printf '{"id":7}\n201'
        """)
        source = (SOURCE / "lib/semaphore-api.sh").read_text()
        self.assertNotIn("proxmox-api-debug.log", source)
        self.library.write_text(source)
        result = subprocess.run([BASH, "-ec", r"""
            source "$ROOT/etc/privatebox/config.env"
            source "$ROOT/usr/local/lib/semaphore-api.sh"
            cookie=$(get_admin_session test)
            token=$(create_api_token "$cookie")
            create_password_environment 1 "$cookie"
            create_proxmox_api_environment 1 "$cookie"
            create_semaphore_api_environment 1 "$token" "$cookie"
        """], env=self.env, cwd=self.root, capture_output=True, timeout=15, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.trace.read_text().count("curl "), 5)
        for value in SECRETS:
            self.assertNotIn(value, self.trace.read_text() + result.stdout + result.stderr)
