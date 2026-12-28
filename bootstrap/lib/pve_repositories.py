"""Plan and apply Proxmox VE repository changes using the node's APT API."""

import argparse
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
from urllib.parse import urlsplit


ENTERPRISE = "pve-enterprise"
COMMUNITY = "pve-no-subscription"
OFFICIAL = {ENTERPRISE: "enterprise.proxmox.com", COMMUNITY: "download.proxmox.com"}
CONFIG = Path("/etc")
LOCK = Path("/run/privatebox-proxmox-optimize.lock")


@dataclass(frozen=True)
class Entry:
    path: str
    index: int
    enabled: bool
    official: bool


def check_host(applying):
    if os.geteuid() != 0 or not (CONFIG / "pve").is_dir():
        raise ValueError("Run as root on the Proxmox VE host.")
    release = (CONFIG / "os-release").read_text()
    version = subprocess.check_output(["pveversion"], text=True, timeout=15)
    if not (re.match(r"^pve-manager/9\.[0-9]+([.-][0-9]+)*/", version)
            and re.search(r'''^VERSION_CODENAME=(trixie|"trixie"|'trixie')$''', release, re.M)):
        raise ValueError("Requires Proxmox VE 9.x on Debian 13 (trixie).")
    if applying and any(os.path.lexists(CONFIG / path) for path in
                        ("pve/corosync.conf", "corosync/corosync.conf")):
        raise ValueError("Only inspection is supported on cluster nodes.")
    hook = CONFIG / "apt/apt.conf.d/no-nag-script"
    if hook.exists():
        print(f"Warning: an existing web UI patch hook remains installed. Review {hook}.", file=sys.stderr)


def pvesh(verb, *args):
    node = socket.gethostname().split(".")[0]
    return subprocess.run(
        ["pvesh", verb, f"/nodes/{node}/apt/repositories", *args],
        check=True, stdout=subprocess.PIPE, text=True, timeout=30,
    ).stdout


def inventory():
    data = json.loads(pvesh("get", "--output-format", "json"))
    if not data["digest"] or data["errors"]:
        raise ValueError("Proxmox could not parse all APT sources. Review the node's Repositories panel.")
    entries = {}
    for file in data["files"]:
        for index, repo in enumerate(file["repositories"]):
            if "deb" not in repo["Types"]:
                continue
            components = repo.get("Components", [])
            for channel in (ENTERPRISE, COMMUNITY, "pve-test", "pvetest"):
                if channel not in components:
                    continue
                enabled = repo["Enabled"]
                if enabled not in (0, 1):
                    raise ValueError("Unknown repository state.")
                if enabled and (channel not in OFFICIAL or repo["Suites"] != ["trixie"]):
                    raise ValueError(f"Check the active {channel} suite in {file['path']} before continuing.")
                if channel not in OFFICIAL or repo["Suites"] != ["trixie"]:
                    continue
                if channel in entries:
                    raise ValueError(f"Multiple {channel} entries. Resolve duplicates in the Repositories panel.")
                uris = repo["URIs"]
                uri = urlsplit(uris[0]) if len(uris) == 1 else None
                # Never toggle a combined stanza or an administrator's custom mirror.
                official = bool(
                    repo["Types"] == ["deb"] and components == [channel] and uri
                    and uri.scheme in ("http", "https") and uri.netloc == OFFICIAL[channel]
                    and uri.path.rstrip("/") == "/debian/pve" and not uri.query and not uri.fragment
                )
                entries[channel] = Entry(file["path"], index, bool(enabled), official)
    return data["digest"], entries


def plan(entries, switch):
    active = {name for name, entry in entries.items() if entry.enabled}
    print("Active PVE channels:", ", ".join(sorted(active)) or "none")
    if not switch:
        if len(active) != 1:
            raise ValueError("Select exactly one PVE channel in the Repositories panel or request --no-subscription.")
        return []
    print("Proxmox recommends the no-subscription channel for testing and non-production use.")
    changes = []
    if COMMUNITY not in active:
        changes.append((COMMUNITY, True))
    if ENTERPRISE in active:
        changes.append((ENTERPRISE, False))
    for channel, enabled in changes:
        if channel in entries and not entries[channel].official:
            raise ValueError(f"Refusing to edit a custom or combined {channel} entry.")
        print("Enable" if enabled else "Disable", channel)
    return changes


def toggle(digest, entry, enabled):
    pvesh("create", "--path", entry.path, "--index", str(entry.index),
          "--enabled", str(int(enabled)), "--digest", digest)


def refresh():
    # Bound individual transfers and retries. Do not interrupt a package install.
    subprocess.run(
        ["apt-get", "--error-on=any", "-o", "Acquire::Retries=2",
         "-o", "Acquire::http::Timeout=30", "-o", "Acquire::https::Timeout=30", "update"],
        check=True, timeout=300,
    )


def apply(digest, entries, changes):
    undo = []
    try:
        for channel, enabled in changes:
            entry = entries.get(channel)
            if entry is None:
                # The native API knows the appropriate repository and keyring for VE 9.
                pvesh("set", "--handle", "no-subscription", "--digest", digest)
            else:
                toggle(digest, entry, enabled)
            new_digest, current = inventory()
            updated = current.get(channel)
            if not updated or not updated.official or updated.enabled != enabled:
                raise ValueError(f"Could not verify the {channel} change.")
            if current != {**entries, channel: updated}:
                raise ValueError("Another PVE channel changed during the update. Inspect repositories.")
            digest, entries = new_digest, current
            undo.append((channel, not enabled))
        if changes and {key for key, entry in entries.items() if entry.enabled} != {COMMUNITY}:
            raise ValueError("Unexpected active channels after the switch.")
        refresh()
    except (Exception, KeyboardInterrupt):
        if changes:
            print("Repository update failed. Check the node's Repositories panel.", file=sys.stderr)
        # Each API write checks a digest. Stop if someone else changed the sources.
        # A newly added standard entry is disabled on rollback, never deleted.
        for channel, previous in reversed(undo):
            try:
                entry = entries[channel]
                if not entry.official or entry.enabled == previous:
                    raise ValueError("Unexpected repository state.")
                toggle(digest, entry, previous)
                digest, entries = inventory()
                if entries[channel].enabled != previous:
                    raise ValueError("Rollback could not be verified.")
                print(f"Restored {channel} enabled={previous}.", file=sys.stderr)
            except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
                print("Rollback stopped. Inspect APT sources before retrying.", file=sys.stderr)
                break
        raise


def interrupted(signum, frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(
        prog="bash bootstrap/proxmox-optimize.sh", allow_abbrev=False,
        description="Inspect Proxmox VE 9 repositories. Only --apply --no-subscription changes the PVE channel.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="preview without changes (default)")
    mode.add_argument("--apply", action="store_true", help="apply the requested plan and refresh APT metadata")
    parser.add_argument("--no-subscription", action="store_true", help="select the no-subscription channel for testing")
    args = parser.parse_args()
    check_host(args.apply)
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)
    if not args.apply:
        _, entries = inventory()
        plan(entries, args.no_subscription)
        print("Dry run complete. No repository changes or APT refresh performed.")
        return
    with LOCK.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("Another repository update is running.")
        digest, entries = inventory()
        changes = plan(entries, args.no_subscription)
        print("Refreshing APT metadata after any requested changes.", flush=True)
        apply(digest, entries, changes)
    print("APT metadata refreshed successfully.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except subprocess.CalledProcessError as exc:
        print(f"{exc.cmd[0]} failed with status {exc.returncode}.", file=sys.stderr)
        sys.exit(exc.returncode if exc.returncode > 0 else 1)
    except subprocess.TimeoutExpired as exc:
        print(f"{exc.cmd[0]} timed out.", file=sys.stderr)
        sys.exit(124)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        sys.exit(f"Repository check failed: {exc}")
