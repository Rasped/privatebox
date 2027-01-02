#!/bin/bash
# Phase 1. Inspect the host before provisioning any resources.
set -euo pipefail
export LC_ALL=C

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
readonly SCRIPT_DIR
readonly LOG_FILE=/tmp/privatebox-bootstrap.log CONFIG_FILE=/tmp/privatebox-config.conf
readonly INTERFACES=/etc/network/interfaces NET=/sys/class/net
readonly CERT_DIR=/etc/privatebox/certs SSH_DIR=/root/.ssh
readonly VMID=9000 STORAGE=local-lvm FIREWALL_ID="${OPNSENSE_VMID:-100}"
readonly SERVICE_NET=10.10.20 HOST_IP=10.10.20.20 MGMT_IP=10.10.20.10 GATEWAY=10.10.20.1
readonly API_USER=automation@pve TOKEN_ID='automation@pve!ansible'
readonly OPTIMIZE="${PRIVATEBOX_OPTIMIZE_HOST:-0}"
DRY_RUN=false
ADD_BRIDGE=false
ADD_VLAN=false
LAN_NIC="${PRIVATEBOX_LAN_NIC:-}"
MISSING=()
WORK=""
BACKUP=""
NEW_BRIDGE=false
NEW_VLAN=false
CREATED_USER=false
OWN_CONFIG=false
LOG_READY=false

report() {
    printf '%s\n' "$1"
    if "$LOG_READY"; then printf '[%(%Y-%m-%d %H:%M:%S)T] %s\n' -1 "$1" >> "$LOG_FILE"; fi
}

fail() {
    printf 'Host preparation failed: %s\n' "$1" >&2
    exit 1
}

cleanup() {
    local status=$?
    trap - EXIT
    set +e
    if (( status != 0 )); then
        if "$CREATED_USER"; then
            # This account did not exist before our successful user add.
            pveum user delete "$API_USER" || printf 'Review incomplete account %s.\n' "$API_USER" >&2
        fi
        if [[ -n "$BACKUP" ]] || "$NEW_BRIDGE" || "$NEW_VLAN"; then
            if cmp -s "$INTERFACES" "$WORK/proposed"; then
                if "$NEW_VLAN"; then ifdown vmbr1.20 || printf 'Inspect vmbr1.20.\n' >&2; fi
                if "$NEW_BRIDGE"; then ifdown vmbr1 || printf 'Inspect vmbr1.\n' >&2; fi
                if [[ -n "$BACKUP" ]]; then
                    cp -p "$BACKUP" "$INTERFACES" || printf 'Restore %s manually.\n' "$BACKUP" >&2
                fi
            else
                printf 'Network configuration changed independently. Inspect %s before retrying.\n' "$INTERFACES" >&2
            fi
        fi
        if "$OWN_CONFIG"; then rm -f -- "$CONFIG_FILE"; fi
    fi
    if [[ -n "$WORK" ]]; then rm -rf -- "$WORK"; fi
    exit "$status"
}

check_platform() {
    local cmd version suite id result
    [[ $EUID -eq 0 && -d /etc/pve ]] || fail "Run as root on Proxmox VE."
    for cmd in pveversion pvesh pvesm pveum ip ifquery ifup ifdown ssh-keygen flock python3; do
        command -v "$cmd" >/dev/null || fail "Missing command: $cmd"
    done
    version=$(pveversion) || fail "Cannot identify Proxmox VE."
    # shellcheck disable=SC1091
    suite=$(source /etc/os-release && printf '%s' "${VERSION_CODENAME:-}")
    [[ "$version" =~ ^pve-manager/9\.([0-9]+)([.-][0-9]+)*/ && "$suite" == trixie ]] ||
        fail "Requires Proxmox VE 9.x on Debian 13 (trixie)."
    case "$OPTIMIZE" in
        0) ;;
        1|no-subscription)
            [[ ! -e /etc/pve/corosync.conf && ! -L /etc/pve/corosync.conf && ! -e /etc/corosync/corosync.conf ]] ||
                fail "Optional repository changes require a standalone host."
            [[ -s "$SCRIPT_DIR/proxmox-optimize.sh" && -s "$SCRIPT_DIR/lib/pve_repositories.py" ]] ||
                fail "Missing repository optimizer files."
            ;;
        *) fail "PRIVATEBOX_OPTIMIZE_HOST must be 0, 1 or no-subscription." ;;
    esac
    [[ "$FIREWALL_ID" =~ ^[1-9][0-9]{2,8}$ && "$FIREWALL_ID" != "$VMID" ]] ||
        fail "Invalid or conflicting OPNSENSE_VMID."
    for id in "$VMID" "$FIREWALL_ID"; do
        result=$(pvesh get /cluster/nextid --vmid "$id") || fail "Guest ID $id is unavailable."
        [[ "$result" == "$id" ]] || fail "Cannot confirm guest ID $id is free."
    done
    NODE=$(hostname -s)
    [[ "$NODE" =~ ^[a-zA-Z0-9][a-zA-Z0-9-]*$ ]] || fail "Invalid node name."
    for cmd in ethtool genisoimage bzip2 curl wget openssl jq; do
        if ! command -v "$cmd" >/dev/null; then MISSING+=("$cmd"); fi
    done
    if ! python3 -I -c 'import bcrypt' 2>/dev/null; then MISSING+=(python3-bcrypt); fi
    if (( ${#MISSING[@]} )); then
        command -v apt-get >/dev/null || fail "Missing apt-get."
        report "Packages to install using configured sources: ${MISSING[*]}"
    fi
}

check_storage() {
    # pvesm text output is in KiB. Column 4 is total size, column 6 is available.
    local available staging
    available=$(pvesm status --storage "$STORAGE" --content images |
        awk -v pool="$STORAGE" '$1 == pool && $3 == "active" {print $6}') || fail "Cannot inspect $STORAGE."
    [[ "$available" =~ ^[0-9]+$ ]] || fail "Missing or inactive VM image storage: $STORAGE."
    (( available >= 26 * 1024 * 1024 )) || fail "Need 26 GiB free on $STORAGE for the 16 and 10 GiB VM disks."
    staging=$(df -Pk /var/tmp | awk 'NR == 2 {print $4}') || fail "Cannot inspect /var/tmp."
    [[ "$staging" =~ ^[0-9]+$ ]] && (( staging >= 5 * 1024 * 1024 )) || fail "Need 5 GiB free in /var/tmp."
    report "Available on $STORAGE: $((available / 1024 / 1024)) GiB."
}

check_files() {
    local file
    for file in "$LOG_FILE" "$CONFIG_FILE"; do
        if [[ -e "$file" || -L "$file" ]]; then
            [[ -f "$file" && -O "$file" && ! -L "$file" && $(stat -c %h "$file") == 1 ]] ||
                fail "Unsafe file: $file"
        fi
    done
    [[ ! -s "$CONFIG_FILE" ]] || fail "Refusing to overwrite an existing $CONFIG_FILE."
    [[ ! -e "$CONFIG_FILE" || $(stat -c %a "$CONFIG_FILE") == 600 ]] ||
        fail "Existing empty configuration must be a private bootstrap reservation."
    [[ -f "$INTERFACES" && ! -L "$INTERFACES" && ! -e "$INTERFACES.new" ]] ||
        fail "Inspect the network configuration and apply or discard any pending Proxmox changes first."
    [[ ! -L "$CERT_DIR" && ! -L "$CERT_DIR/privatebox.key" && ! -L "$CERT_DIR/privatebox.crt" ]] ||
        fail "Unexpected certificate symlink."
    if [[ -e "$CERT_DIR/privatebox.key" || -e "$CERT_DIR/privatebox.crt" ]]; then
        [[ -f "$CERT_DIR/privatebox.key" && -O "$CERT_DIR/privatebox.key" &&
           -f "$CERT_DIR/privatebox.crt" && -O "$CERT_DIR/privatebox.crt" ]] || fail "Incomplete TLS pair."
    fi
    [[ -r "$SCRIPT_DIR/lib/password-generator.sh" && -s "$SCRIPT_DIR/lib/phonetic-words.txt" ]] ||
        fail "Password generator files are missing."
}

check_account() {
    # jq may still need to be installed. Parse the JSON with the host's Python.
    local exists
    exists=$(pveum user list --output-format json | python3 -I -c '
import json, sys
users = json.load(sys.stdin)
if not isinstance(users, list):
    sys.exit(1)
print(int(any(user["userid"] == sys.argv[1] for user in users)))' "$API_USER") ||
        fail "Cannot verify the automation account."
    [[ "$exists" == 0 ]] || fail "Existing $API_USER account found. Its tokens and permissions were left unchanged."
}

check_ssh() {
    local key="$SSH_DIR/id_ed25519" auth="$SSH_DIR/authorized_keys" public derived
    [[ ! -L "$SSH_DIR" && ! -L "$key" && ! -L "$key.pub" ]] || fail "Unexpected SSH key symlink."
    # Proxmox normally links root's authorized_keys into pmxcfs.
    if [[ -L "$auth" && "$(readlink -f "$auth")" != /etc/pve/priv/authorized_keys ]]; then
        fail "Unexpected authorized_keys destination."
    fi
    if [[ -e "$key" || -e "$key.pub" ]]; then
        [[ -f "$key" && -f "$key.pub" && -O "$key" && -O "$key.pub" ]] || fail "Incomplete SSH key pair."
        public=$(cat "$key.pub")
        derived=$(ssh-keygen -y -P '' -f "$key") || fail "Cannot use the existing SSH key without a passphrase."
        [[ "$public" != *$'\n'* && "$public" == "ssh-ed25519 "*" privatebox@"* &&
           "$(awk '{print $1,$2}' <<< "$derived")" == "$(awk '{print $1,$2}' <<< "$public")" ]] ||
            fail "The guest would receive an unrelated root SSH key. Use a dedicated fresh host."
    fi
}

# ifquery reads the active interfaces file and its included fragments.
select_lan_nic() {
    local path nic addresses config
    local -a candidates=()
    for path in "$NET"/*; do
        nic=${path##*/}
        [[ -z "$LAN_NIC" || "$LAN_NIC" == "$nic" ]] || continue
        [[ "$nic" =~ ^[a-zA-Z0-9_][a-zA-Z0-9_-]*$ && -e "$path/device" && ! -d "$path/wireless" &&
           ! -e "$path/master" && $(<"$path/type") == 1 ]] || continue
        if compgen -G "$path/upper_*" >/dev/null; then continue; fi
        addresses=$(ip -o addr show dev "$nic" scope global) || fail "Cannot inspect $nic."
        [[ -z "$addresses" ]] || continue
        if awk -v nic="$nic" '
            $1 ~ /^(bridge-ports|bond-slaves|bond-members|vlan-raw-device)$/ {
                for (i=2; i<=NF; i++) if ($i==nic) used=1
            } END { exit !used }' <<< "$AUTO_CONFIG"; then continue; fi
        if config=$(ifquery "$nic" 2>/dev/null); then
            grep -Eq '^[[:space:]]*iface [^ ]+ inet manual([[:space:]]|$)' <<< "$config" || continue
        fi
        candidates+=("$nic")
    done
    (( ${#candidates[@]} == 1 )) ||
        fail "Need one unused Ethernet port. Set PRIVATEBOX_LAN_NIC to select one. Candidates: ${candidates[*]:-none}."
    LAN_NIC=${candidates[0]}
}

check_live_bridge() {
    [[ -e "$NET/vmbr1/brif/$LAN_NIC" && -r "$NET/vmbr1/bridge/vlan_filtering" &&
       $(<"$NET/vmbr1/bridge/vlan_filtering") == 1 ]] || fail "vmbr1 is not VLAN-aware on $LAN_NIC."
}

check_live_vlan() {
    ip -d -o link show dev vmbr1.20 | grep -Eq 'vmbr1\.20@vmbr1:.*vlan .*id 20( |$)' ||
        fail "Unexpected VLAN parent or tag for vmbr1.20."
    ip -4 -o addr show dev vmbr1.20 | awk -v cidr="$HOST_IP/24" '$4==cidr {ok=1} END {exit !ok}' ||
        fail "Missing services address on vmbr1.20."
}

check_lan_cable() {
    local flags
    flags=$(<"$NET/$LAN_NIC/flags")
    [[ "$flags" =~ ^0x[[:xdigit:]]+$ ]] || fail "Cannot inspect LAN port $LAN_NIC."
    if [[ -d "$NET/vmbr1/bridge" ]]; then
        local -a members=("$NET/vmbr1/brif/"*)
        (( ${#members[@]} == 1 )) && [[ -e "$NET/vmbr1/brif/$LAN_NIC" ]] ||
            fail "Expected only $LAN_NIC on vmbr1. Check for existing guests or extra ports."
        (( flags & 1 )) || fail "LAN port $LAN_NIC is down on the existing bridge."
    fi
    # Down interfaces may only report carrier after bridge activation.
    if (( flags & 1 )); then
        [[ $(<"$NET/$LAN_NIC/carrier") == 0 ]] ||
            fail "Unplug the LAN cable from $LAN_NIC until installation finishes."
    fi
}

inspect_network() {
    local config port addresses
    WAN_BRIDGE=$(ip -4 route show default | awk '{for (i=1;i<NF;i++) if ($i=="dev") print $(i+1)}')
    [[ "$WAN_BRIDGE" =~ ^vmbr[0-9]+$ && "$WAN_BRIDGE" != vmbr1 && -d "$NET/$WAN_BRIDGE/bridge" ]] ||
        fail "Expected one default IPv4 route through a WAN bridge distinct from vmbr1."
    PROXMOX_IP=$(ip -4 -o addr show dev "$WAN_BRIDGE" scope global | awk 'NR==1 {split($4,a,"/");print a[1]}')
    [[ "$PROXMOX_IP" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "No WAN bridge IPv4 address."
    AUTO_CONFIG=$(ifquery -a) || fail "Cannot read the network configuration."
    if config=$(ifquery vmbr1 2>/dev/null); then
        port=$(awk '$1=="bridge-ports" && NF==2 {print $2}' <<< "$config")
        [[ "$port" =~ ^[a-zA-Z0-9_][a-zA-Z0-9_-]*$ && -e "$NET/$port/device" && ( -z "$LAN_NIC" || "$LAN_NIC" == "$port" ) ]] &&
            grep -Eq '^[[:space:]]*bridge-vlan-aware[[:space:]]+(yes|1|on)([[:space:]]|$)' <<< "$config" ||
            fail "Existing vmbr1 requires a compatible physical port and VLAN filtering. Configuration preserved."
        LAN_NIC="$port"
        if [[ -e "$NET/vmbr1" ]]; then check_live_bridge; fi
    else
        [[ ! -e "$NET/vmbr1" ]] || fail "Unmanaged vmbr1 found. Refusing to replace it."
        select_lan_nic
        ADD_BRIDGE=true
    fi
    if config=$(ifquery vmbr1.20 2>/dev/null); then
        [[ $(awk '$1=="address" {print $2}' <<< "$config") == "$HOST_IP/24" ]] ||
            fail "Existing vmbr1.20 has conflicting address settings."
        if [[ -e "$NET/vmbr1.20" ]]; then check_live_vlan; fi
    else
        [[ ! -e "$NET/vmbr1.20" ]] || fail "Unmanaged vmbr1.20 found. Refusing to replace it."
        ADD_VLAN=true
    fi
    check_lan_cable
    addresses=$(ip -4 -o addr show) || fail "Cannot inspect IPv4 addresses."
    # Include secondary addresses and supernets, not just the three Services IPs.
    python3 -I -c '
import ipaddress, sys
reserved = [ipaddress.ip_network(f"10.10.{v}.0/24") for v in range(10, 71, 10)]
for line in sys.stdin:
    if not line.strip():
        continue
    _, device, family, cidr, *_ = line.split()
    device = device.split("@")[0]
    if device == "vmbr1.20":
        if cidr != sys.argv[1] + "/24":
            sys.exit("Unexpected Services address on vmbr1.20")
        continue
    network = ipaddress.ip_network(cidr, strict=False)
    for subnet in reserved:
        if network.overlaps(subnet):
            sys.exit(f"{device} ({cidr}) overlaps PrivateBox network {subnet}.")
' "$HOST_IP" <<< "$addresses" || fail "Check host IPv4 subnets. No addresses were changed."
    report "WAN: $WAN_BRIDGE ($PROXMOX_IP). LAN: vmbr1 on $LAN_NIC. Services: vmbr1.20 ($HOST_IP/24)."
}

prepare_files() {
    if [[ ! -e "$CONFIG_FILE" ]]; then
        (umask 077; set -C; : > "$CONFIG_FILE")
        OWN_CONFIG=true
    fi
    if [[ ! -e "$LOG_FILE" ]]; then (umask 077; set -C; : > "$LOG_FILE"); fi
    chmod 600 "$LOG_FILE" "$CONFIG_FILE"
    LOG_READY=true
    WORK=$(mktemp -d /etc/network/.privatebox.XXXXXXXX)
    cp -p "$INTERFACES" "$WORK/original"
}

install_dependencies() {
    if (( ${#MISSING[@]} )); then
        local -a apt=(apt-get -o Acquire::Retries=2 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30)
        if [[ "$OPTIMIZE" == 0 ]]; then
            "${apt[@]}" update || fail "Check the configured APT repositories."
        fi
        DEBIAN_FRONTEND=noninteractive "${apt[@]}" install -y -- "${MISSING[@]}" ||
            fail "Could not install required dependencies."
        local cmd
        for cmd in "${MISSING[@]}"; do
            if [[ "$cmd" == python3-bcrypt ]]; then
                python3 -I -c 'import bcrypt' || fail "Python bcrypt still missing."
            else
                command -v "$cmd" >/dev/null || fail "$cmd still missing."
            fi
        done
    fi
}

configure_network() {
    cmp -s "$INTERFACES" "$WORK/original" || fail "Network settings changed during preparation."
    cp -p "$WORK/original" "$WORK/proposed"
    if "$ADD_BRIDGE" || "$ADD_VLAN"; then
        if "$ADD_BRIDGE"; then
            cat >> "$WORK/proposed" <<EOF

auto vmbr1
iface vmbr1 inet manual
    bridge-ports $LAN_NIC
    bridge-stp off
    bridge-fd 0
    bridge-vlan-aware yes
    bridge-vids 2-4094
EOF
        fi
        if "$ADD_VLAN"; then
            cat >> "$WORK/proposed" <<EOF

auto vmbr1.20
iface vmbr1.20 inet static
    address $HOST_IP/24
EOF
        fi
        ifquery -i "$WORK/proposed" -a >/dev/null || fail "Invalid proposed network configuration."
        cmp -s "$INTERFACES" "$WORK/original" || fail "Network settings changed during preparation."
        local backup
        backup=$(mktemp "$INTERFACES.privatebox.XXXXXXXX")
        cp -p "$WORK/original" "$backup"
        cp -p "$WORK/proposed" "$WORK/next"
        mv "$WORK/next" "$INTERFACES"
        BACKUP="$backup"
        report "Network backup: $BACKUP"
    fi
    if [[ ! -e "$NET/vmbr1" ]]; then
        NEW_BRIDGE=true
        # Plain ifup can leave the new bridge's Ethernet port administratively down.
        ifup --with-depends vmbr1 || fail "Could not activate vmbr1."
        # IFF_UP is independent of carrier. An unplugged trial port is expected.
        local flags
        flags=$(<"$NET/$LAN_NIC/flags")
        [[ "$flags" =~ ^0x[[:xdigit:]]+$ ]] && (( flags & 1 )) ||
            fail "LAN port $LAN_NIC did not come up on vmbr1."
    fi
    check_live_bridge
    check_lan_cable
    if [[ ! -e "$NET/vmbr1.20" ]]; then
        NEW_VLAN=true
        ifup vmbr1.20 || fail "Could not activate vmbr1.20."
    fi
    check_live_vlan
}

prepare_ssh() {
    local key="$SSH_DIR/id_ed25519" auth="$SSH_DIR/authorized_keys" public
    if [[ ! -e "$key" ]]; then
        install -d -m 700 "$SSH_DIR"
        ssh-keygen -q -t ed25519 -f "$key" -N "" -C "privatebox@$NODE" </dev/null
    fi
    public=$(cat "$key.pub")
    # Match the key material even if the existing entry has restrictions or a different comment.
    if [[ ! -f "$auth" ]] || ! grep -Fq " $(awk '{print $2}' <<< "$public")" "$auth"; then
        (umask 077; printf '\n%s\n' "$public" >> "$auth")
    fi
}

prepare_tls() {
    local key="$CERT_DIR/privatebox.key" cert="$CERT_DIR/privatebox.crt" a b
    if [[ -e "$key" || -e "$cert" ]]; then
        chmod 600 "$key"
        a=$(openssl pkey -in "$key" -passin pass: -pubout) || fail "Cannot read TLS key."
        b=$(openssl x509 -in "$cert" -pubkey -noout) || fail "Cannot read TLS certificate."
        [[ "$a" == "$b" ]] && openssl x509 -in "$cert" -checkend 0 -noout >/dev/null ||
            fail "Existing TLS pair mismatched or expired. Files preserved."
        return
    fi
    install -d -m 700 "$CERT_DIR"
    openssl req -x509 -noenc -days 3650 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 \
        -subj '/C=DK/O=PrivateBox/CN=privatebox.lan' \
        -addext "subjectAltName=IP:$MGMT_IP,DNS:privatebox.lan,DNS:semaphore.lan,DNS:adguard.lan,DNS:portainer.lan,DNS:opnsense.lan,DNS:proxmox.lan" \
        -keyout "$WORK/privatebox.key" -out "$WORK/privatebox.crt"
    install -m 600 "$WORK/privatebox.key" "$key"
    install -m 644 "$WORK/privatebox.crt" "$cert"
}

write_config() {
    local admin services token
    # shellcheck source=lib/password-generator.sh
    source "$SCRIPT_DIR/lib/password-generator.sh"
    admin=$(generate_password admin)
    services=$(generate_password services)
    [[ -n "$admin" && -n "$services" && "$admin" != "$services" ]] || fail "Password generation failed."

    pveum user add "$API_USER" --comment "PrivateBox automation" || fail "Cannot create $API_USER."
    CREATED_USER=true
    token=$(pveum user token add "$API_USER" ansible --privsep 1 --output-format json 2>/dev/null |
        jq -er --arg id "$TOKEN_ID" 'select(."full-tokenid" == $id) | .value | strings | select(length > 0)' 2>/dev/null) ||
        fail "Could not generate the automation token."
    local path role
    while read -r path role; do
        pveum acl modify "$path" --users "$API_USER" --tokens "$TOKEN_ID" --roles "$role" ||
            fail "Could not grant $role on $path."
    done <<EOF
/vms PVEVMAdmin
/storage PVEDatastoreUser
/nodes PVEAuditor
EOF

    # Later stages source these assignments as Bash. Keep the compatibility names.
    {
        printf 'WAN_BRIDGE=%q\nPROXMOX_IP=%q\nPROXMOX_NODE=%q\n' "$WAN_BRIDGE" "$PROXMOX_IP" "$NODE"
        printf 'SERVICES_NETWORK=%q\nSERVICES_GATEWAY=%q\nSERVICES_NETMASK=24\n' "$SERVICE_NET" "$GATEWAY"
        printf 'MGMT_VM_IP=%q\nPROXMOX_SERVICES_IP=%q\n' "$MGMT_IP" "$HOST_IP"
        printf 'VMID=%q\nVM_USERNAME=debian\nVM_MEMORY=2048\nVM_CORES=2\nVM_DISK_SIZE=10G\nVM_STORAGE=%q\n' "$VMID" "$STORAGE"
        printf 'ADMIN_PASSWORD=%q\nSERVICES_PASSWORD=%q\n' "$admin" "$services"
        printf 'PROXMOX_TOKEN_ID=%q\nPROXMOX_TOKEN_SECRET=%q\nPROXMOX_API_HOST=%q\n' "$TOKEN_ID" "$token" "$HOST_IP"
        printf 'STATIC_IP=%q\nGATEWAY=%q\nNETMASK=24\n' "$MGMT_IP" "$GATEWAY"
        printf 'CONTAINER_HOST_IP=%q\nPROXMOX_HOST=%q\n' "$MGMT_IP" "$HOST_IP"
    } > "$CONFIG_FILE"
}

main() {
    case "${1:-}" in
        --help|-h) printf 'Usage: bash prepare-host.sh [--dry-run]\nSet PRIVATEBOX_LAN_NIC to select a free Ethernet port.\n'; return ;;
        --dry-run) DRY_RUN=true ;;
        "") ;;
        *) fail "Unknown option: $1" ;;
    esac
    (( $# <= 1 )) || fail "Unexpected arguments."
    if ! "$DRY_RUN"; then
        exec 7>/run/privatebox-prepare-host.lock
        flock -n 7 || fail "Host preparation already running."
    fi
    check_platform
    check_files
    check_storage
    check_account
    check_ssh
    inspect_network
    local -a repo_options=()
    if [[ "$OPTIMIZE" == no-subscription ]]; then repo_options+=(--no-subscription); fi
    if "$DRY_RUN"; then
        if [[ "$OPTIMIZE" != 0 ]]; then
            bash "$SCRIPT_DIR/proxmox-optimize.sh" --dry-run "${repo_options[@]}"
        fi
        report "Dry run complete. No host changes made."
        return
    fi
    trap cleanup EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP
    prepare_files
    if [[ "$OPTIMIZE" != 0 ]]; then
        report "Running optional Proxmox repository refresh (mode: $OPTIMIZE)."
        bash "$SCRIPT_DIR/proxmox-optimize.sh" --apply "${repo_options[@]}"
        report "Proxmox repository refresh complete."
    fi
    install_dependencies
    prepare_tls
    configure_network
    prepare_ssh
    write_config
    report "Host preparation complete. Private configuration: $CONFIG_FILE"
}

main "$@"
