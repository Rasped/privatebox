#!/bin/bash
# Host-side orchestration. Provision once, then monitor and verify the guest.
set -euo pipefail
export LC_ALL=C TERM="${TERM:-dumb}"
IS_TTY=false
if [[ -t 1 ]]; then IS_TTY=true; fi
export IS_TTY

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
readonly SCRIPT_DIR
# These two paths are also used by the phase scripts.
export LOG_FILE=/tmp/privatebox-bootstrap.log
readonly CONFIG_FILE=/tmp/privatebox-config.conf
readonly STATE_DIR=/var/lib/privatebox/bootstrap
readonly CHECKPOINT="$STATE_DIR/guest.conf"
readonly MGMT_ID=9000
readonly GUEST_TIMEOUT="${PRIVATEBOX_GUEST_TIMEOUT:-1500}"
readonly CHECK_TIMEOUT="${PRIVATEBOX_VERIFY_TIMEOUT:-180}"
readonly FIREWALL_ID="${OPNSENSE_VMID:-100}"
DRY_RUN=false
RESUME=false
OUTPUT_MODE=--verbose
LOG_READY=false
OWN_CONFIG=false
SAVE_ON_FAILURE=false
VERIFY_LOG=""
PHASE=preflight

usage() {
    cat <<EOF
Usage: bash bootstrap/bootstrap.sh [--dry-run] [--resume] [--quiet | --verbose]

  --dry-run       Check prerequisites and print the plan without changing the host
  --resume        Retry guest monitoring and verification after VM creation
  --quiet         Reduce output from the VM deployment scripts
  --verbose, -v   Show detailed deployment output (default)
  --help, -h      Display this help

Run on the Proxmox host as root. A normal run prepares the host, deploys
OPNsense, provisions the management VM, then monitors and verifies the guest.
Set PRIVATEBOX_GUEST_TIMEOUT ($GUEST_TIMEOUT) or PRIVATEBOX_VERIFY_TIMEOUT
($CHECK_TIMEOUT) in seconds. The host log is $LOG_FILE.
EOF
}

log() {
    printf '[%(%Y-%m-%d %H:%M:%S)T] %s\n' -1 "$1" >> "$LOG_FILE"
}

report() {
    printf '%s\n' "$1"
    log "$1"
}

fail() {
    printf 'Error: %s\n' "$1" >&2
    if "$LOG_READY"; then log "ERROR: $1"; fi
    exit "${2:-1}"
}

save_credentials() {
    local credentials
    credentials=$(mktemp "$STATE_DIR/credentials.XXXXXXXX") || return 1
    printf 'Admin password: %s\nServices password: %s\n' "$ADMIN_PASSWORD" "$SERVICES_PASSWORD" > "$credentials" || return 1
    report "Retrieve credentials from $credentials as root. Remove it after storing them securely."
}

cleanup() {
    local status=$?
    trap - EXIT
    if (( status != 0 )) && "$SAVE_ON_FAILURE" && [[ ! -f "$CHECKPOINT" ]]; then
        save_credentials || printf 'Could not save credentials for recovery.\n' >&2
    fi
    if "$OWN_CONFIG"; then
        rm -f -- "$CONFIG_FILE" || status=1
    fi
    if [[ -n "$VERIFY_LOG" ]]; then rm -f -- "$VERIFY_LOG" || status=1; fi
    if (( status != 0 )); then
        printf 'Bootstrap stopped during %s. See %s.\n' "$PHASE" "$LOG_FILE" >&2
        if [[ -f "$CHECKPOINT" ]]; then
            printf 'Resolve the error, then retry with --resume. Existing VMs will be preserved.\n' >&2
        fi
    fi
    exit "$status"
}

check_ids_free() {
    local id result
    for id in "$@"; do
        result=$(pvesh get /cluster/nextid --vmid "$id") ||
            fail "Cannot confirm guest ID $id is free. Refusing to replace existing guests."
        [[ "$result" == "$id" ]] || fail "Unexpected response for guest ID $id."
    done
}

check_plan() {
    local file cmd seconds
    [[ "${PRIVATEBOX_DHCP:-dnsmasq}" =~ ^(dnsmasq|kea)$ ]] || fail "PRIVATEBOX_DHCP must be dnsmasq or kea."
    local -a required=(verify-install.sh)
    if ! "$RESUME"; then
        required+=(prepare-host.sh proxmox-optimize.sh deploy-opnsense.sh create-vm.sh setup-guest.sh
                   lib/password-generator.sh lib/phonetic-words.txt lib/semaphore-api.sh lib/opnsense_nano.py ../ansible/files/opnsense/create-apikey.php)
    fi
    for file in "${required[@]}"; do
        [[ -s "$SCRIPT_DIR/$file" && -r "$SCRIPT_DIR/$file" ]] || fail "Missing or empty bootstrap file: $file"
    done
    [[ $EUID -eq 0 && -d /etc/pve ]] || fail "Run as root on the Proxmox host."
    for cmd in pvesh qm ssh timeout flock mktemp; do
        command -v "$cmd" >/dev/null || fail "Missing required command: $cmd"
    done
    for seconds in "$GUEST_TIMEOUT" "$CHECK_TIMEOUT"; do
        [[ "$seconds" =~ ^[1-9][0-9]{0,5}$ ]] || fail "Timeouts must be between 1 and 999999 seconds."
    done
    [[ "$FIREWALL_ID" =~ ^[1-9][0-9]{2,8}$ && "$FIREWALL_ID" != "$MGMT_ID" ]] ||
        fail "Invalid or conflicting OPNSENSE_VMID."
    if [[ -e "$STATE_DIR" || -L "$STATE_DIR" ]]; then
        [[ -d "$STATE_DIR" && -O "$STATE_DIR" && ! -L "$STATE_DIR" ]] || fail "Unsafe bootstrap state directory."
    fi
    [[ ! -e "$CONFIG_FILE" && ! -L "$CONFIG_FILE" ]] ||
        fail "Existing $CONFIG_FILE found. Inspect it before retrying. It may contain credentials."
    if "$RESUME"; then
        [[ -s "$CHECKPOINT" && -O "$CHECKPOINT" && ! -L "$CHECKPOINT" ]] || fail "No valid guest checkpoint to resume."
        printf 'Plan: monitor the existing guest and verify services. Skip host preparation and VM creation.\n'
    else
        [[ "${OPNSENSE_START:-true}" == true ]] ||
            fail "Full bootstrap requires a running firewall. Use deploy-opnsense.sh directly to stage a stopped VM."
        [[ ! -e "$CHECKPOINT" && ! -L "$CHECKPOINT" ]] || fail "Guest checkpoint exists. Use --resume."
        check_ids_free "$FIREWALL_ID" "$MGMT_ID"
        printf 'Plan: prepare host, deploy OPNsense %s, create management VM %s and verify services.\n' "$FIREWALL_ID" "$MGMT_ID"
    fi
}

init_run() {
    # This lock also protects direct invocations that do not use quickstart.
    exec 8>/run/privatebox-bootstrap.lock
    flock -n 8 || fail "Another bootstrap is running."
    install -d -m 700 "$STATE_DIR"
    if [[ -e "$LOG_FILE" || -L "$LOG_FILE" ]]; then
        [[ -f "$LOG_FILE" && -O "$LOG_FILE" && ! -L "$LOG_FILE" ]] || fail "Unsafe log path: $LOG_FILE"
        chmod 600 "$LOG_FILE"
    else
        (umask 077; set -C; : > "$LOG_FILE") || fail "Cannot create a private log."
    fi
    LOG_READY=true
    trap cleanup EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP
    # Reserve the fixed path exclusively before prepare-host writes credentials.
    (umask 077; set -C; : > "$CONFIG_FILE") || fail "Cannot create private configuration."
    OWN_CONFIG=true
    log "Bootstrap starting (resume=$RESUME)"
}

run_phase() {
    PHASE="$1"
    shift
    report "$PHASE"
    # Keep the lock in this shell. A phase may start long-lived QEMU processes.
    bash "$SCRIPT_DIR/$1" "${@:2}" 8>&- || fail "$PHASE failed." "$?"
}

load_config() {
    local name
    unset VMID VM_USERNAME STATIC_IP ADMIN_PASSWORD SERVICES_PASSWORD
    [[ -s "$CONFIG_FILE" && -O "$CONFIG_FILE" && ! -L "$CONFIG_FILE" ]] || fail "Missing generated configuration."
    # Only the current run's reserved file is loaded. Never log the assignments.
    # shellcheck disable=SC1090
    source "$CONFIG_FILE"
    for name in VMID VM_USERNAME STATIC_IP ADMIN_PASSWORD SERVICES_PASSWORD; do
        [[ -n "${!name:-}" ]] || fail "Missing configuration field: $name"
    done
    [[ "$VMID" == "$MGMT_ID" ]] || fail "Unexpected management VM ID."
}

save_checkpoint() {
    # Keep only fields needed by monitoring and verify-install, never the PVE token.
    local temp
    temp=$(mktemp "$STATE_DIR/guest.XXXXXXXX")
    {
        printf 'VMID=%q\nVM_USERNAME=%q\nSTATIC_IP=%q\n' "$VMID" "$VM_USERNAME" "$STATIC_IP"
        printf 'ADMIN_PASSWORD=%q\nSERVICES_PASSWORD=%q\n' "$ADMIN_PASSWORD" "$SERVICES_PASSWORD"
        printf 'SAVED_FIREWALL_ID=%q\n' "$FIREWALL_ID"
    } > "$temp"
    mv -- "$temp" "$CHECKPOINT"
}

provision() {
    check_ids_free "$MGMT_ID"
    run_phase "Phase 1: host preparation" prepare-host.sh
    load_config
    SAVE_ON_FAILURE=true
    check_ids_free "$FIREWALL_ID"
    run_phase "Phase 2: OPNsense deployment" deploy-opnsense.sh "$OUTPUT_MODE"
    check_ids_free "$MGMT_ID"
    run_phase "Phase 3: management VM provisioning" create-vm.sh "$OUTPUT_MODE"
    save_checkpoint
    SAVE_ON_FAILURE=false
}

resume_guest() {
    PHASE="guest recovery"
    cat "$CHECKPOINT" > "$CONFIG_FILE"
    load_config
    local id status
    [[ "${SAVED_FIREWALL_ID:-}" =~ ^[1-9][0-9]{2,8}$ ]] || fail "Invalid firewall ID in checkpoint."
    for id in "$SAVED_FIREWALL_ID" "$VMID"; do
        status=$(qm status "$id") || fail "Cannot find saved VM $id."
        [[ "$status" == "status: running" ]] || fail "Saved VM $id is not running."
    done
    report "Resuming guest monitoring without provisioning."
}

wait_for_guest() {
    PHASE="Phase 4: guest configuration"
    report "$PHASE"
    local deadline=$((SECONDS + GUEST_TIMEOUT)) next_update=$((SECONDS + 30))
    local remaining limit marker line status progress seen=0 count
    local -a ssh_args=(-n -o BatchMode=yes -o ConnectTimeout=5 -o LogLevel=ERROR
                       -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null
                       -i "${SSH_KEY_PATH:-/root/.ssh/id_ed25519}")
    while (( SECONDS < deadline )); do
        remaining=$((deadline - SECONDS))
        limit=$((remaining < 15 ? remaining : 15))
        (( limit > 0 )) || break
        if marker=$(timeout -k 2s "${limit}s" ssh "${ssh_args[@]}" "$VM_USERNAME@$STATIC_IP" \
                    'cat /etc/privatebox-install-complete 2>/dev/null'); then
            count=0
            status=""
            while IFS= read -r line; do
                count=$((count + 1))
                status="${line%$'\r'}"
                if (( count > seen )) && [[ "$status" == PROGRESS:* ]]; then
                    progress="${status#PROGRESS:}"
                    progress="${progress//"$ADMIN_PASSWORD"/[redacted]}"
                    progress="${progress//"$SERVICES_PASSWORD"/[redacted]}"
                    report "  $progress"
                fi
            done <<< "$marker"
            if [[ -n "$marker" ]]; then seen=$count; fi
            case "$status" in
                SUCCESS) return 0 ;;
                ERROR) fail "Guest setup reported an error. Inspect /var/log/privatebox-guest-setup.log on the guest." ;;
            esac
        fi
        if (( SECONDS >= next_update )); then
            report "Waiting for guest setup to finish..."
            next_update=$((SECONDS + 30))
        fi
        remaining=$((deadline - SECONDS))
        (( remaining > 0 )) || break
        sleep "$((remaining < 5 ? remaining : 5))"
    done
    fail "Guest setup timed out after $GUEST_TIMEOUT seconds." 124
}

verify_guest() {
    PHASE="service verification"
    report "Verifying installation"
    local status=0
    # The current verifier logs a health failure but returns zero. Isolate its
    # log so an older failed run cannot invalidate a successful retry.
    VERIFY_LOG=$(mktemp "$STATE_DIR/verify.XXXXXXXX")
    PHASE4_PROGRESS_SHOWN=true LOG_FILE="$VERIFY_LOG" timeout -k 5s "${CHECK_TIMEOUT}s" \
        bash "$SCRIPT_DIR/verify-install.sh" | sed '/Installation verified$/d' || status=$?
    # The verifier writes this line even when a service failed.
    sed '/Installation verification completed successfully$/d' "$VERIFY_LOG" >> "$LOG_FILE"
    if (( status == 124 )); then fail "Verification timed out after $CHECK_TIMEOUT seconds." 124; fi
    if (( status != 0 )); then fail "Verification failed." "$status"; fi
    if grep -Fq 'WARNING: Some services failed health checks' "$VERIFY_LOG"; then
        fail "Service health checks failed. Check the log before retrying."
    fi
    grep -Fq 'Installation verification completed successfully' "$VERIFY_LOG" ||
        fail "Verifier did not confirm completion."
}

finish() {
    PHASE="credential delivery"
    report "Management VM $VMID: ssh $VM_USERNAME@$STATIC_IP"
    report "Dashboard: https://privatebox.lan (use $STATIC_IP for DNS)"
    report "Services: https://adguard.lan, https://portainer.lan, https://semaphore.lan"
    report "OPNsense credentials on Proxmox: /etc/privatebox/opnsense/console and trusted (SSH key)"
    report "Infrastructure: https://opnsense.lan, https://proxmox.lan"
    # Never route passwords through report() or redirected stdout.
    if "$IS_TTY"; then
        printf 'Admin password: %s\nServices password: %s\n' "$ADMIN_PASSWORD" "$SERVICES_PASSWORD"
    else
        save_credentials || fail "Could not save credentials."
    fi
    rm -f -- "$CHECKPOINT"
    report "Installation complete. Log: $LOG_FILE"
}

main() {
    for arg in "$@"; do
        case "$arg" in
            --dry-run) DRY_RUN=true ;;
            --resume) RESUME=true ;;
            --quiet) OUTPUT_MODE=--quiet ;;
            --verbose|-v) OUTPUT_MODE=--verbose ;;
            --help|-h) usage; return ;;
            *) fail "Unknown option: $arg. Use --help for usage." ;;
        esac
    done
    check_plan
    if "$DRY_RUN"; then
        printf 'Dry run complete. No changes made.\n'
        return
    fi
    init_run
    if "$RESUME"; then resume_guest; else provision; fi
    wait_for_guest
    verify_guest
    finish
}

main "$@"
