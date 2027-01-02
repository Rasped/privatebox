#!/bin/bash
# PrivateBox installer for a fresh Proxmox VE 9 host.
set -euo pipefail

readonly REPO_URL="https://github.com/Rasped/privatebox"
# Pin the bootstrap snapshot independently of the moving development branch.
readonly DEFAULT_COMMIT="afad71e3889b0bc2620c6fd80d19afdf60685a85"
readonly APT_GUIDE="https://pve.proxmox.com/wiki/Package_Repositories"

dry_run=false
assume_yes=false
keep_checkout=false
verbose=false
ref_kind=""
revision="$DEFAULT_COMMIT"
install_git=false
checkout=""
local_source=""
unset PRIVATEBOX_LOCAL_COMMIT

usage() {
    cat <<EOF
Usage: bash quickstart.sh [options]

  --dry-run          Check the host and print a plan without making changes
  --yes              Approve installation without a prompt (required without a TTY)
  --no-cleanup       Keep this run's checkout and print its path
  --local            Use this checkout's committed HEAD for bootstrap and playbooks
  --commit SHA       Use a full 40-character Git commit ID
  --tag NAME         Use a PrivateBox Git tag
  --branch NAME      Use a development branch
  --verbose, -v      Show detailed bootstrap output
  --help, -h         Show this help

Default bootstrap commit: $DEFAULT_COMMIT
Choose at most one revision option. Only use revisions you trust to run as root.
EOF
}

die() {
    printf 'Error: %s\n' "$*" >&2
    exit 1
}

parse_args() {
    while (( $# )); do
        case "$1" in
            --dry-run) dry_run=true ;;
            --yes) assume_yes=true ;;
            --no-cleanup) keep_checkout=true ;;
            --verbose|-v) verbose=true ;;
            --help|-h) usage; exit 0 ;;
            --local)
                [[ -z "$ref_kind" ]] || die "Choose only one revision option."
                ref_kind=local
                ;;
            --branch|--tag|--commit)
                [[ -z "$ref_kind" ]] || die "Choose only one revision option."
                [[ -n "${2:-}" && "$2" != -* ]] || die "$1 requires a value."
                ref_kind="${1#--}"
                revision="$2"
                shift
                ;;
            *) die "Unknown option '$1'. See --help." ;;
        esac
        shift
    done

    ref_kind="${ref_kind:-commit}"
    case "$ref_kind" in
        local)
            command -v git >/dev/null || die "--local requires Git on the host."
            local_source=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
            [[ -e "$local_source/.git" ]] || die "Run --local from a PrivateBox Git checkout."
            local changes
            local -x GIT_ALLOW_PROTOCOL=file
            revision=$(git -C "$local_source" rev-parse --verify 'HEAD^{commit}') ||
                die "Cannot resolve local HEAD."
            [[ "$revision" =~ ^[0-9a-f]{40}$ ]] || die "Expected a full local commit ID."
            if ! git -C "$local_source" grep -q PRIVATEBOX_LOCAL_COMMIT "$revision" -- bootstrap/create-vm.sh ||
                ! git -C "$local_source" grep -q LOCAL_PLAYBOOK_COMMIT "$revision" -- bootstrap/setup-guest.sh; then
                die "Committed HEAD lacks local playbook support. Check the installer revision."
            fi
            changes=$(git --no-optional-locks -C "$local_source" status --porcelain --untracked-files=normal) ||
                die "Cannot check local changes."
            if [[ -n "$changes" ]]; then
                printf 'Warning: uncommitted changes and untracked files will be excluded from the installation.\n' >&2
            fi
            fetch_ref=$revision
            ;;
        commit)
            [[ "$revision" =~ ^[0-9a-fA-F]{40}$ ]] || die "Provide a full 40-character commit ID."
            revision="${revision,,}"
            fetch_ref="$revision"
            ;;
        branch|tag)
            if [[ "$ref_kind" == branch ]]; then
                fetch_ref="refs/heads/$revision"
            else
                fetch_ref="refs/tags/$revision"
            fi
            if command -v git >/dev/null; then
                git check-ref-format "$fetch_ref" || die "Invalid Git $ref_kind."
            else
                # Check ref syntax locally before proposing a Git install.
                case "$fetch_ref/" in
                    *[[:cntrl:][:space:]]*|*'~'*|*'^'*|*':'*|*'?'*|*'*'*|*'['*|*'\'*|*'@{'*|*..*|*//*|*/.*|*.lock/*)
                        die "Invalid Git $ref_kind." ;;
                esac
                [[ "$revision" != *. ]] || die "Invalid Git $ref_kind."
            fi
            ;;
    esac
}

check_vm_ids() {
    local id result
    for id in "$OPNSENSE_VMID" 9000; do
        # The cluster API checks QEMU guests, templates and containers on all nodes.
        result=$(pvesh get /cluster/nextid --vmid "$id") ||
            die "Cannot confirm that guest ID $id is free. Check the Proxmox error above."
        [[ "$result" == "$id" ]] || die "Unexpected Proxmox response for guest ID $id."
    done
}

check_host() {
    [[ $EUID -eq 0 ]] || die "Run this script as root on the Proxmox VE host."
    [[ -d /etc/pve && -r /etc/os-release ]] || die "Proxmox VE host required."
    local cmd version suite
    for cmd in pveversion pvesh qm ip curl wget mktemp flock timeout; do
        command -v "$cmd" >/dev/null || die "Missing required command: $cmd"
    done

    version=$(pveversion) || die "Cannot determine the Proxmox VE version."
    # shellcheck disable=SC1091
    suite=$(source /etc/os-release && printf '%s' "${VERSION_CODENAME:-}") ||
        die "Cannot read the Debian release."
    [[ "$version" =~ ^pve-manager/9\.[0-9]+([.-][0-9]+)*/ && "$suite" == trixie ]] ||
        die "Requires Proxmox VE 9.x on Debian 13 (trixie). Found $version on ${suite:-unknown}."
    printf 'Host: %s on Debian %s\n' "$version" "$suite"

    export OPNSENSE_VMID="${OPNSENSE_VMID:-100}"
    [[ "$OPNSENSE_VMID" =~ ^[1-9][0-9]{2,8}$ && "$OPNSENSE_VMID" != 9000 ]] ||
        die "Invalid or conflicting OPNSENSE_VMID."
    check_vm_ids

    local route
    route=$(ip -4 route show default) || die "Cannot inspect the IPv4 gateway."
    [[ "$route" != *$'\n'* && "$route" =~ [[:space:]]dev[[:space:]](vmbr[0-9]+)([[:space:]]|$) &&
       "${BASH_REMATCH[1]}" != vmbr1 ]] || die "Expected one default IPv4 route through a WAN bridge distinct from vmbr1."
    printf 'Upstream: %s\n' "$route"

    if ! command -v git >/dev/null; then
        install_git=true
        command -v apt-get >/dev/null || die "Git is missing and apt-get is unavailable."
    fi
}

show_plan() {
    printf '\nPrivateBox installation plan\n'
    printf '  Bootstrap %s: %s\n' "$ref_kind" "$revision"
    if "$install_git"; then
        printf '  Git is missing. Refresh APT metadata and install Git using configured sources.\n'
    fi
    if [[ -n "$local_source" ]]; then
        printf '  Use this commit for both bootstrap and Semaphore from %s.\n' "$local_source"
        printf '  Images and packages still require network access.\n'
    else
        printf '  Download the selected revision from %s into a private directory.\n' "$REPO_URL"
    fi
    printf '  Keep the upstream isolated. Proxmox management stays on that network.\n'
    printf '  LAN port: %s. Keep it unplugged until setup finishes.\n' "${PRIVATEBOX_LAN_NIC:-automatic selection by host preparation}"
    printf '  Keep the current router running. Disconnect the trial LAN to end the test.\n'
    printf '  Bootstrap will change host networking, package configuration and credentials.\n'
    printf '  Create OPNsense VM %s and management VM 9000 using a signed Nano firewall image.\n' "$OPNSENSE_VMID"
    if "$keep_checkout"; then
        printf '  Retain the checkout after this run.\n'
    fi
}

confirm_installation() {
    if "$assume_yes"; then
        return
    fi
    [[ -t 0 ]] || die "Unattended installation requires --yes. Use --dry-run to inspect the plan."
    local answer
    if ! read -r -p "Proceed with installation? [y/N] " answer || [[ ! "$answer" =~ ^[Yy]([Ee][Ss])?$ ]]; then
        printf 'Installation cancelled.\n'
        exit 0
    fi
}

ensure_git() {
    if "$install_git"; then
        local -a apt=(apt-get -o Acquire::Retries=2 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30)
        "${apt[@]}" update || die "APT update failed. Check your configured repositories: $APT_GUIDE"
        "${apt[@]}" install -y git || die "Git installation failed. Check your configured repositories: $APT_GUIDE"
        command -v git >/dev/null || die "Git is still unavailable after installation."
        if [[ "$ref_kind" != commit ]]; then
            git check-ref-format "$fetch_ref" || die "Invalid Git $ref_kind."
        fi
    fi
}

cleanup() {
    if "$keep_checkout"; then
        printf 'Checkout retained at %s\n' "$checkout"
    else
        rm -rf -- "$checkout" || printf 'Could not remove %s\n' "$checkout" >&2
    fi
}

download_repository() {
    local resolved
    checkout=$(mktemp -d /tmp/privatebox-quickstart.XXXXXXXXXX) || die "Cannot allocate a checkout directory."
    trap cleanup EXIT
    printf 'Checkout: %s\n' "$checkout"
    git init --quiet "$checkout"
    # Fetch only the requested namespace or exact commit. Leave Git's diagnostics visible.
    if [[ -n "$local_source" ]]; then
        local -x GIT_ALLOW_PROTOCOL=file
    fi
    GIT_TERMINAL_PROMPT=0 timeout --kill-after=10s 180s git -C "$checkout" fetch --no-tags --depth=1 "${local_source:-$REPO_URL}" "$fetch_ref" ||
        die "Cannot fetch $ref_kind '$revision'. Check the revision and network connection."
    resolved=$(git -C "$checkout" rev-parse --verify 'FETCH_HEAD^{commit}') || die "The requested revision is not a commit."
    if [[ ( "$ref_kind" == commit || "$ref_kind" == local ) && "$resolved" != "$revision" ]]; then
        die "Fetched commit does not match the requested commit."
    fi
    git -C "$checkout" checkout --quiet --detach "$resolved"
    if [[ -n "$local_source" ]]; then
        # Send only the selected commit and its tree, without parent history
        # or the source checkout's Git configuration, hooks or reflogs.
        git -C "$checkout" rev-list --objects --no-object-names --no-walk "$resolved" |
            git -C "$checkout" pack-objects --stdout > "$checkout/.git/playbooks.pack" ||
            die "Cannot prepare local playbooks."
        export PRIVATEBOX_LOCAL_COMMIT="$resolved"
    fi
    printf 'Bootstrap commit: %s\n' "$resolved"
    if command -v logger >/dev/null; then
        logger -t privatebox-quickstart "Bootstrap commit: $resolved" || printf 'Could not write to the system log.\n' >&2
    fi
}

main() {
    parse_args "$@"
    check_host
    show_plan
    if "$dry_run"; then
        printf 'Dry run complete. No changes made. Remote revision availability was not checked.\n'
        return
    fi
    confirm_installation

    # Serialize local installs because the bootstrap shares host files and VM IDs.
    exec 9>/run/privatebox-quickstart.lock
    flock -n 9 || die "Another PrivateBox installation is running or the lock is unavailable."
    ensure_git
    download_repository

    local -a bootstrap_args=(--quiet)
    if "$verbose"; then
        bootstrap_args=(--verbose)
    fi
    local status
    cd "$checkout"
    [[ -f ./bootstrap/bootstrap.sh ]] || die "Bootstrap script missing from the selected revision."
    check_vm_ids
    if bash ./bootstrap/bootstrap.sh "${bootstrap_args[@]}" 9>&-; then
        printf 'PrivateBox bootstrap completed. See /tmp/privatebox-bootstrap.log for details.\n'
    else
        status=$?
        printf 'Bootstrap failed (exit %s). See /tmp/privatebox-bootstrap.log for details.\n' "$status" >&2
        exit "$status"
    fi
}

main "$@"
