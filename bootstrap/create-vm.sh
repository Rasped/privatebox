#!/bin/bash
# Phase 3. Provision the Debian management VM, then hand off to guest setup.
set -euo pipefail
export LC_ALL=C
umask 077

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
readonly SCRIPT_DIR
readonly CONFIG=/tmp/privatebox-config.conf LOG=/tmp/privatebox-bootstrap.log
readonly CERTS=/etc/privatebox/certs SSH_DIR=/root/.ssh
readonly AUTH="$SSH_DIR/authorized_keys" IDENTITY="$SSH_DIR/id_ed25519"
readonly CACHE=/var/lib/vz/template/cache
readonly BUILD=20261217-2695
readonly IMAGE="debian-13-genericcloud-amd64-$BUILD.qcow2"
readonly URL="https://cloud.debian.org/images/cloud/trixie/$BUILD/$IMAGE"
# From the dated Debian directory's SHA512SUMS. Update together with BUILD.
readonly SHA512=95353a3ba8480eb3560ccbb6cff82738d9d0fb066cc30fff9ce8d6978468f8cb82d5b935b8f150d3f481f33dba62be6b2236e7a79111e33569762269867a2e42
readonly BOOT_TIMEOUT=300
readonly -a GUEST_FIELDS=(VM_USERNAME ADMIN_PASSWORD SERVICES_PASSWORD STATIC_IP GATEWAY NETMASK
    PROXMOX_TOKEN_ID PROXMOX_TOKEN_SECRET PROXMOX_API_HOST PROXMOX_NODE)
DRY_RUN=false
QUIET=false
LOG_READY=false
CREATE_ATTEMPTED=false
AUTH_ATTEMPTED=false
WORK=""
PARTIAL=""

report() {
    printf '%s\n' "$1"
    if "$LOG_READY"; then printf '[%(%F %T)T] %s\n' -1 "$1" >> "$LOG"; fi
}

fail() {
    report "Management VM provisioning failed: $1" >&2
    exit 1
}

cleanup() {
    local status=$?
    trap - EXIT
    set +e
    if [[ -n "$PARTIAL" ]]; then rm -f -- "$PARTIAL"; fi
    if [[ -n "$WORK" ]]; then rm -rf -- "$WORK"; fi
    if (( status != 0 )) && "$CREATE_ATTEMPTED"; then
        printf 'Inspect VM %s and %s before retrying. No guest was stopped or deleted by cleanup.\n' "$VMID" "$LOG" >&2
        if "$AUTH_ATTEMPTED"; then
            printf 'Review key privatebox-semaphore-%s in %s. Revoke it if abandoning this VM.\n' "$UUID" "$AUTH" >&2
        fi
    fi
    exit "$status"
}

private_file() {
    [[ -s "$1" && -f "$1" && -O "$1" && ! -L "$1" && $(stat -c '%a:%h' "$1") == 600:1 ]]
}

load_config() {
    private_file "$CONFIG" || fail "Expected a private host preparation file at $CONFIG."
    local name value line
    local -A fields=()
    # prepare-host writes one printf %q assignment per line. Its generated
    # values are printable single words. Decode backslash quotes without eval.
    while IFS= read -r line || [[ -n "$line" ]]; do
        name=${line%%=*}
        [[ "$name" =~ ^[A-Z][A-Z0-9_]*$ && "$line" == *=* && ! -v "fields[$name]" ]] ||
            fail "Malformed or duplicate host configuration field."
        # shellcheck disable=SC2162
        IFS= read value <<< "${line#*=}" || fail "Invalid value for $name."
        [[ "$value" =~ ^[a-zA-Z0-9_.@*+=!/-]+$ ]] || fail "Unexpected characters in $name."
        fields[$name]=$value
    done < "$CONFIG"
    for name in "${GUEST_FIELDS[@]}" VMID VM_MEMORY VM_CORES VM_DISK_SIZE VM_STORAGE \
        SERVICES_GATEWAY SERVICES_NETMASK PROXMOX_HOST; do
        [[ -n "${fields[$name]:-}" ]] || fail "Missing field $name."
        printf -v "$name" '%s' "${fields[$name]}"
    done
    export -n ADMIN_PASSWORD SERVICES_PASSWORD PROXMOX_TOKEN_SECRET
    [[ "$VMID" == 9000 && "$VM_USERNAME" == debian && "$STATIC_IP" == 10.10.20.10 &&
        "$GATEWAY" == 10.10.20.1 && "$SERVICES_GATEWAY" == "$GATEWAY" &&
        "$NETMASK" == 24 && "$SERVICES_NETMASK" == "$NETMASK" &&
        "$PROXMOX_HOST" == 10.10.20.20 && "$PROXMOX_API_HOST" == "$PROXMOX_HOST" ]] ||
        fail "Unexpected management VM or services network."
    [[ "$VM_MEMORY" =~ ^[1-9][0-9]{2,6}$ && "$VM_CORES" =~ ^[1-9][0-9]{0,2}$ &&
        "$VM_DISK_SIZE" =~ ^[1-9][0-9]{0,4}G$ && "$VM_STORAGE" =~ ^[a-zA-Z][a-zA-Z0-9_.-]*$ ]] ||
        fail "Invalid VM resources or storage."
    [[ "$PROXMOX_TOKEN_ID" == 'automation@pve!ansible' && "$ADMIN_PASSWORD" != "$SERVICES_PASSWORD" ]] ||
        fail "Unexpected automation identity or duplicate passwords."
}

check_free() {
    local result
    result=$(pvesh get /cluster/nextid --vmid "$VMID") || fail "Guest ID $VMID is unavailable."
    [[ "$result" == "$VMID" ]] || fail "Cannot confirm guest ID $VMID is free."
}

check_auth() {
    # Proxmox normally links authorized_keys into pmxcfs.
    if [[ -L "$AUTH" ]]; then
        [[ $(readlink -f "$AUTH") == /etc/pve/priv/authorized_keys ]] || fail "Unexpected authorization symlink."
    fi
    [[ -f "$AUTH" && -O "$AUTH" && -w "$AUTH" && $(stat -Lc %a "$AUTH") =~ ^6[04][04]$ ]] ||
        fail "Check root SSH authorization from host preparation."
}

check_inputs() {
    local public derived certkey privatekey file
    for file in "$SCRIPT_DIR/setup-guest.sh" "$SCRIPT_DIR/lib/semaphore-api.sh"; do
        [[ -s "$file" && -f "$file" && ! -L "$file" ]] && bash -n "$file" || fail "Missing or invalid $file."
    done
    [[ ! -L "$SSH_DIR" && ! -L "$IDENTITY.pub" && -s "$IDENTITY.pub" ]] && private_file "$IDENTITY" ||
        fail "Missing or unsafe host SSH identity."
    public=$(<"$IDENTITY.pub")
    derived=$(ssh-keygen -y -P '' -f "$IDENTITY") || fail "Host SSH key is unusable."
    [[ "$public" =~ ^ssh-ed25519\ [A-Za-z0-9+/=]+\ privatebox@[A-Za-z0-9.-]+$ &&
        "${public% *}" == "$(awk '{print $1,$2}' <<< "$derived")" ]] || fail "Unexpected host public key."
    check_auth
    [[ ! -L "$CERTS" && ! -L "$CERTS/privatebox.crt" ]] && private_file "$CERTS/privatebox.key" ||
        fail "Missing or unsafe TLS files."
    privatekey=$(openssl pkey -in "$CERTS/privatebox.key" -passin pass: -pubout) || fail "Cannot read TLS key."
    certkey=$(openssl x509 -in "$CERTS/privatebox.crt" -pubkey -noout) || fail "Cannot read certificate."
    [[ "$privatekey" == "$certkey" ]] && openssl x509 -in "$CERTS/privatebox.crt" -checkend 0 -noout >/dev/null ||
        fail "TLS certificate expired or mismatched."
}

preflight() {
    local cmd version suite available
    [[ $EUID -eq 0 && -d /etc/pve ]] || fail "Run as root on Proxmox VE."
    for cmd in pveversion pvesh pvesm qm curl sha512sum ssh ssh-keygen openssl tar flock timeout ip; do
        command -v "$cmd" >/dev/null || fail "Missing command $cmd."
    done
    version=$(pveversion) || fail "Cannot identify Proxmox VE."
    # shellcheck disable=SC1091
    suite=$(source /etc/os-release && printf '%s' "${VERSION_CODENAME:-}")
    [[ "$version" =~ ^pve-manager/9\.([0-9]+)([.-][0-9]+)*/ && "$suite" == trixie ]] ||
        fail "Requires Proxmox VE 9.x on Debian 13 (trixie)."
    load_config
    check_free
    available=$(pvesm status --storage "$VM_STORAGE" --content images |
        awk -v pool="$VM_STORAGE" '$1 == pool && $3 == "active" {print $6}') || fail "Cannot inspect storage."
    [[ "$available" =~ ^[0-9]+$ ]] && (( available >= ${VM_DISK_SIZE%G} * 1024 * 1024 )) ||
        fail "Need $VM_DISK_SIZE available on active image storage $VM_STORAGE."
    ip -4 -o addr show dev vmbr1.20 | awk -v ip="$PROXMOX_HOST/24" '$4 == ip {found=1} END {exit !found}' ||
        fail "Expected $PROXMOX_HOST/24 on vmbr1.20."
    check_inputs
    if [[ -e "$LOG" || -L "$LOG" ]]; then
        [[ -f "$LOG" && -O "$LOG" && ! -L "$LOG" && $(stat -c '%a:%h' "$LOG") == 600:1 ]] ||
            fail "Unsafe bootstrap log."
    fi
    report "Plan: Debian 13 ($BUILD), VM $VMID on $VM_STORAGE, $VM_DISK_SIZE disk, VLAN 20 at $STATIC_IP."
}

init_run() {
    exec 7>/run/privatebox-create-vm.lock
    flock -n 7 || fail "Another management VM deployment is running."
    check_free
    if [[ ! -e "$LOG" ]]; then (set -C; : > "$LOG") || fail "Cannot reserve private log."; fi
    LOG_READY=true
    WORK=$(mktemp -d /run/privatebox-vm.XXXXXXXXXX)
    trap cleanup EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP
    UUID=$(</proc/sys/kernel/random/uuid)
    [[ "$UUID" =~ ^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$ ]] || fail "Cannot allocate a VM UUID."
}

verified() {
    local digest
    digest=$(sha512sum "$1") && [[ "${digest%% *}" == "$SHA512" ]]
}

prepare_image() {
    local file
    mkdir -p "$CACHE"
    [[ -d "$CACHE" && ! -L "$CACHE" && -O "$CACHE" && $(stat -c %a "$CACHE") =~ ^7[05][05]$ ]] ||
        fail "Unsafe image cache."
    for file in "$CACHE/$IMAGE" "$CACHE/debian-13-genericcloud-amd64.qcow2"; do
        if [[ -f "$file" && -O "$file" && ! -L "$file" && $(stat -c '%a:%h' "$file") =~ ^6[04][04]:1$ ]] &&
            verified "$file"; then
            DISK_IMAGE=$file
            report "Verified cached Debian image $BUILD."
            return
        fi
    done
    report "Downloading Debian genericcloud $BUILD."
    PARTIAL=$(mktemp "$CACHE/.privatebox.XXXXXXXXXX")
    curl -q --proto '=https' --proto-redir '=https' --location --fail --show-error --silent \
        --connect-timeout 15 --max-time 600 --retry 2 --retry-max-time 1200 --output "$PARTIAL" "$URL" ||
        fail "Debian image download failed."
    verified "$PARTIAL" || fail "Debian image SHA-512 mismatch. Refusing to import."
    DISK_IMAGE="$CACHE/$IMAGE"
    mv -fT -- "$PARTIAL" "$DISK_IMAGE"
    PARTIAL=""
}

check_identity() {
    local config
    config=$(qm config "$VMID") || fail "Cannot inspect VM $VMID."
    grep -Eq "^smbios1: (.*,)?uuid=$UUID(,|$)" <<< "$config" || fail "VM $VMID identity changed."
    MAC=$(awk -F '[=,]' '/^net0: virtio=/{print tolower($2)}' <<< "$config")
    [[ "$MAC" =~ ^([0-9a-f]{2}:){5}[0-9a-f]{2}$ ]] || fail "Unexpected VM network adapter."
}

run_qm() {
    if "$QUIET"; then
        qm "$@" >> "$LOG" 2>&1 || fail "qm $1 failed. See $LOG."
    else
        qm "$@" 2>&1 | tee -a "$LOG" || fail "qm $1 failed. See $LOG."
    fi
}

create_vm() {
    report "Creating management VM $VMID."
    check_free
    CREATE_ATTEMPTED=true
    # The pinned image defaults to debian. Explicit --ciuser makes Proxmox
    # emit a deprecated scalar user field, so cloud-init exits 2 on success.
    run_qm create "$VMID" --name privatebox-management --smbios1 "uuid=$UUID" \
        --memory "$VM_MEMORY" --cores "$VM_CORES" --cpu host --agent enabled=1 \
        --net0 virtio,bridge=vmbr1,tag=20 --serial0 socket --vga serial0 \
        --scsihw virtio-scsi-pci --scsi0 "$VM_STORAGE:0,import-from=$DISK_IMAGE" --boot order=scsi0 \
        --ide2 "$VM_STORAGE:cloudinit" --sshkeys "$IDENTITY.pub" --ciupgrade 0 \
        --ipconfig0 "ip=$STATIC_IP/$NETMASK,gw=$GATEWAY" --nameserver "$GATEWAY" \
        --onboot 0 --startup order=2
    check_identity
    run_qm resize "$VMID" scsi0 "$VM_DISK_SIZE"
    check_identity
    # QEMU outlives this script and must not inherit the provisioning lock.
    run_qm start "$VMID" 7>&-
}

guest() {
    local policy=$1 limit=$2
    shift 2
    timeout -k 5 "$limit" ssh -T -F /dev/null -i "$IDENTITY" -b "$PROXMOX_HOST" \
        -o BatchMode=yes -o IdentitiesOnly=yes -o ConnectTimeout=5 -o LogLevel=ERROR \
        -o "StrictHostKeyChecking=$policy" -o "UserKnownHostsFile=$WORK/known_hosts" \
        "$VM_USERNAME@$STATIC_IP" "$@"
}

check_peer() {
    local actual
    check_identity
    actual=$(ip neigh show to "$STATIC_IP" dev vmbr1.20 |
        awk '{for (i=1;i<NF;i++) if ($i=="lladdr") print tolower($(i+1))}') || fail "Cannot identify management peer."
    [[ "$actual" == "$MAC" ]] || fail "Management IP does not match the VM adapter. Check for an address conflict."
}

wait_for_guest() {
    local deadline=$((SECONDS + BOOT_TIMEOUT)) remote
    report "Waiting for SSH and cloud-init at $STATIC_IP."
    while (( SECONDS < deadline )); do
        if [[ $(timeout 10 qm status "$VMID") == "status: running" ]] &&
            remote=$(guest accept-new 12 'sudo -n cat /sys/class/dmi/id/product_uuid' </dev/null 2>> "$LOG"); then
            [[ "${remote,,}" == "$UUID" ]] || fail "Unexpected guest UUID at $STATIC_IP."
            check_peer
            guest yes 180 'sudo -n cloud-init status --wait' </dev/null >> "$LOG" 2>&1 ||
                fail "Cloud-init failed or timed out. Inspect the guest console and $LOG."
            return
        fi
        sleep 5
    done
    fail "Timed out waiting for VM $VMID. Check its console and $LOG."
}

stage_guest() {
    local name dir="$WORK/payload"
    local -a extra=()
    mkdir "$dir"
    for name in "${GUEST_FIELDS[@]}"; do
        printf '%s=%q\n' "$name" "${!name}"
    done > "$dir/config.env"
    if [[ -n "${PRIVATEBOX_LOCAL_COMMIT:-}" ]]; then
        [[ "$PRIVATEBOX_LOCAL_COMMIT" =~ ^[0-9a-f]{40}$ ]] || fail "Invalid local commit."
        printf 'LOCAL_PLAYBOOK_COMMIT=%s\n' "$PRIVATEBOX_LOCAL_COMMIT" >> "$dir/config.env"
        cp "$SCRIPT_DIR/../.git/playbooks.pack" "$dir/playbooks.pack"
        extra+=(playbooks.pack)
    fi
    printf '%s\n' "$PROXMOX_HOST" > "$dir/proxmox-host"
    cp "$CERTS/privatebox.crt" "$CERTS/privatebox.key" "$SCRIPT_DIR/setup-guest.sh" \
        "$SCRIPT_DIR/lib/semaphore-api.sh" "$dir/"
    # Semaphore gets a distinct key, revocable independently of the host identity.
    ssh-keygen -q -t ed25519 -N '' -C "privatebox-semaphore-$UUID" -f "$WORK/semaphore" </dev/null
    cp "$WORK/semaphore" "$dir/proxmox_ssh_key"

    check_peer
    report "Transferring the private setup files over SSH."
    tar -C "$dir" -cf - config.env proxmox-host privatebox.crt privatebox.key setup-guest.sh semaphore-api.sh proxmox_ssh_key "${extra[@]}" |
        guest yes 60 'sudo -n sh -ec "umask 077; mkdir /run/privatebox-incoming; tar -C /run/privatebox-incoming -xf -"' ||
        fail "Guest transfer failed. Check /run/privatebox-incoming on the VM."

    # Keep secrets out of cloud-init, command arguments and the host log.
    guest yes 60 'sudo -n bash -s' <<'GUEST' || fail "Guest file installation failed."
set -euo pipefail
umask 077
cd /run/privatebox-incoming
trap 'rm -rf -- /run/privatebox-incoming' EXIT
install -d -m 700 /root/.credentials
install -d -m 755 /etc/privatebox /etc/privatebox/certs
install -m 600 config.env /etc/privatebox/config.env
install -m 600 proxmox_ssh_key /root/.credentials/proxmox_ssh_key
install -m 644 proxmox-host /etc/privatebox-proxmox-host
install -m 644 privatebox.crt /etc/privatebox/certs/privatebox.crt
# The rootful Semaphore container runs as UID 1001 and mounts certs read-only.
install -m 400 -o 1001 -g 0 privatebox.key /etc/privatebox/certs/privatebox.key
install -D -m 700 setup-guest.sh /usr/local/bin/setup-guest.sh
install -D -m 600 semaphore-api.sh /usr/local/lib/semaphore-api.sh
source /etc/privatebox/config.env
if [[ -n "${LOCAL_PLAYBOOK_COMMIT:-}" ]]; then
    install -m 600 playbooks.pack /run/privatebox-playbooks.pack
fi
printf '%s:%s\n' "$VM_USERNAME" "$ADMIN_PASSWORD" | chpasswd
# Preserve the original administrator login after the key-only bootstrap.
printf 'PasswordAuthentication no\nMatch User debian\n    PasswordAuthentication yes\n' > /etc/ssh/sshd_config.d/00-privatebox.conf
sshd -t
systemctl reload ssh
GUEST
}

start_setup() {
    check_peer
    run_qm set "$VMID" --onboot 1
    check_auth
    AUTH_ATTEMPTED=true
    # Ansible can request a PTY with ssh -tt. Keep forwarding and user rc disabled.
    printf '\nrestrict,pty,from="%s" %s\n' "$STATIC_IP" "$(<"$WORK/semaphore.pub")" >> "$AUTH" ||
        fail "Cannot authorize the Semaphore key."
    # systemd owns the setup job after SSH disconnects. Preserve the marker
    # contract used by bootstrap.sh, including unexpected script failures.
    guest yes 30 'sudo -n bash -s' <<'GUEST' || fail "Cannot start privatebox-setup.service."
set -eu
systemd-run --unit=privatebox-setup --property=Type=exec /bin/bash -c '
    /bin/bash /usr/local/bin/setup-guest.sh || {
        printf "ERROR\n" >> /etc/privatebox-install-complete
        exit 1
    }'
GUEST
}

main() {
    local arg
    for arg in "$@"; do
        case "$arg" in
            --quiet) QUIET=true ;;
            --verbose) QUIET=false ;;
            --dry-run) DRY_RUN=true ;;
            --help|-h)
                printf 'Usage: bash bootstrap/create-vm.sh [--dry-run] [--quiet|--verbose]\n'
                printf 'Run after host preparation. Preview checks local prerequisites without creating a VM.\n'
                return ;;
            *) fail "Unknown option." ;;
        esac
    done
    preflight
    if "$DRY_RUN"; then
        report "No changes made. Image verification and guest checks run during deployment."
        return
    fi
    init_run
    prepare_image
    create_vm
    wait_for_guest
    stage_guest
    start_setup
    report "Management VM $VMID running at $STATIC_IP. Guest setup started."
}

main "$@"
