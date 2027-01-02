#!/bin/bash
# Phase 2. Provision the signed Nano image with both links initially down.
set -euo pipefail
export LC_ALL=C
umask 077

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
readonly SCRIPT_DIR
readonly CONFIG_FILE=/tmp/privatebox-config.conf
readonly HELPER="$SCRIPT_DIR/lib/opnsense_nano.py" API_SCRIPT="$SCRIPT_DIR/../ansible/files/opnsense/create-apikey.php"
readonly VMID=${OPNSENSE_VMID:-100} VM_NAME=${OPNSENSE_VM_NAME:-privatebox-opnsense}
readonly POOL=${OPNSENSE_VM_STORAGE:-local-lvm} START=${OPNSENSE_START:-true}
readonly FIREWALL=10.10.20.1 HOST_IP=10.10.20.20
readonly RELEASE=26.7 IMAGE=OPNsense-26.7-nano-amd64.img KEY=OPNsense-26.7.pub
# Installed after the signed image. Needs matching base and kernel sets and a MINT snapshot
# at https://pkg.opnsense.org/FreeBSD:15:amd64/26.7/. Test a clean installation before raising it.
readonly UPDATE=26.7.11
readonly URL="https://pkg.opnsense.org/releases/$RELEASE"
readonly SHA256=28d5e2f37e40d87468a924e3006ef10e2ddc6de485b85333d9e3958c84d0cb9d
readonly KEY_SHA256=9f3b76ffef38fb6405595038b324b61043c9a2c375ae5c151d628508e9a845ce
readonly SIG_SHA256=ed785dbe161d018203f9b7c5a56ae993ec486b42218a82dc3e7f6089c47486c8
readonly CACHE=/var/tmp/privatebox-nano LOG_DIR=/var/log/privatebox
readonly LOG="$LOG_DIR/opnsense-$VMID-deployment.log" MARKER="$LOG_DIR/opnsense-$VMID.deployed"
readonly BOOT_TIMEOUT=300
DRY_RUN=false
QUIET=false
WORK=""
PENDING=""
LOG_READY=false
CREATE_ATTEMPTED=false
CDROM=''
WAN=${WAN_BRIDGE:-vmbr0}

usage() {
    cat <<'HELP'
Usage: bash bootstrap/deploy-opnsense.sh [--dry-run] [--quiet|--verbose] [--help]
  --dry-run   Check local prerequisites and show the plan without changes.
  --quiet     Show milestones only.
  --verbose   Include Proxmox command output (default).

OPNSENSE_VMID defaults to 100. ID 9000 is reserved.
OPNSENSE_VM_NAME defaults to privatebox-opnsense and OPNSENSE_VM_STORAGE to local-lvm.
OPNSENSE_START=false stages a stopped VM only, without configuration or a completion marker.
HELP
}

report() {
    printf '%s\n' "$1"
    if "$LOG_READY"; then printf '[%(%F %T)T] %s\n' -1 "$1" >> "$LOG"; fi
}

fail() {
    report "OPNsense deployment failed: $1" >&2
    exit 1
}

cleanup() {
    local status=$?
    trap - EXIT
    set +e
    if [[ -n "$WORK" ]]; then rm -rf -- "$WORK"; fi
    if [[ -n "$PENDING" ]]; then rm -f -- "$PENDING"; fi
    # Failed or interrupted PVE tasks can leave IDs in an ambiguous state.
    # Never stop or destroy a guest from an error handler.
    if (( status != 0 )) && "$CREATE_ATTEMPTED"; then
        printf 'Inspect VM %s, its ISO, /etc/privatebox/opnsense and %s before retrying.\n' "$VMID" "$LOG" >&2
    fi
    exit "$status"
}

check_free() {
    local result
    result=$(pvesh get /cluster/nextid --vmid "$1") || fail "Guest ID $1 is unavailable."
    [[ "$result" == "$1" ]] || fail "Cannot confirm guest ID $1 is free."
}

check_lan_disconnected() {
    local path
    for path in /sys/class/net/vmbr1/brif/*; do
        # The firewall tap has no physical device. Only inspect the external ports.
        local nic=${path##*/}
        [[ -e "/sys/class/net/$nic/device" ]] || continue
        [[ $(<"/sys/class/net/$nic/carrier") == 0 ]] ||
            fail "Unplug the LAN cable from $nic before enabling DHCP."
    done
}

check_network() {
    if [[ -e "$CONFIG_FILE" || -L "$CONFIG_FILE" ]]; then
        [[ -f "$CONFIG_FILE" && -O "$CONFIG_FILE" && ! -L "$CONFIG_FILE" && $(stat -c '%a:%h' "$CONFIG_FILE") == 600:1 ]] ||
            fail "Unsafe bootstrap configuration."
        # Read only the simple bridge assignment written by prepare-host.
        WAN=$(awk '/^WAN_BRIDGE=/{print substr($0,12)}' "$CONFIG_FILE")
    fi
    [[ "$WAN" =~ ^vmbr[0-9]+$ && "$WAN" != vmbr1 && -d "/sys/class/net/$WAN/bridge" &&
        -d /sys/class/net/vmbr1/bridge ]] || fail "Expected distinct WAN and LAN bridges."
    if "$START"; then
        check_lan_disconnected
        ip -4 -o addr show dev vmbr1.20 | awk -v ip="$HOST_IP/24" '$4 == ip {found=1} END {exit !found}' ||
            fail "Expected $HOST_IP/24 on vmbr1.20. Run host preparation first."
    fi
}

preflight() {
    local cmd version suite available staging
    [[ $EUID -eq 0 && -d /etc/pve ]] || fail "Run as root on Proxmox VE."
    [[ "$VMID" =~ ^[1-9][0-9]{2,8}$ && "$VMID" != 9000 ]] || fail "Invalid or reserved VM ID."
    [[ "$VM_NAME" =~ ^[a-zA-Z0-9]([a-zA-Z0-9.-]*[a-zA-Z0-9])?$ ]] || fail "Invalid VM name."
    [[ "$POOL" =~ ^[a-zA-Z][a-zA-Z0-9_.-]*$ ]] || fail "Invalid storage name."
    [[ "$START" == true || "$START" == false ]] || fail "OPNSENSE_START must be true or false."
    local -a required=(pveversion pvesh pvesm qm flock bzip2 dd openssl curl sha256sum)
    if "$START"; then required+=(python3 ssh ssh-keygen ip ping unshare mount umount genisoimage isoinfo); fi
    for cmd in "${required[@]}"; do
        command -v "$cmd" >/dev/null || fail "Missing command $cmd. Check host preparation."
    done
    version=$(pveversion) || fail "Cannot identify Proxmox VE."
    # shellcheck disable=SC1091
    suite=$(source /etc/os-release && printf '%s' "${VERSION_CODENAME:-}")
    [[ "$version" =~ ^pve-manager/9\.([0-9]+)([.-][0-9]+)*/ && "$suite" == trixie ]] ||
        fail "Requires Proxmox VE 9.x on Debian 13 (trixie)."
    check_free "$VMID"
    available=$(pvesm status --storage "$POOL" --content images |
        awk -v pool="$POOL" '$1 == pool && $3 == "active" {print $6}') || fail "Cannot inspect storage."
    [[ "$available" =~ ^[0-9]+$ ]] && (( available >= 16 * 1024 * 1024 )) || fail "Need 16 GiB free on active image storage $POOL."
    staging=$(df -Pk /var/tmp | awk 'NR == 2 {print $4}') || fail "Cannot inspect /var/tmp."
    [[ "$staging" =~ ^[0-9]+$ ]] && (( staging >= 5 * 1024 * 1024 )) || fail "Need 5 GiB free in /var/tmp."
    check_network
    if "$START"; then
        [[ -s "$HELPER" && -s "$API_SCRIPT" ]] || fail "Nano installer files missing."
        [[ ! -L /etc/privatebox && ! -e /etc/privatebox/opnsense && ! -L /etc/privatebox/opnsense ]] ||
            fail "Preserve and inspect existing firewall credentials."
        python3 -I -c 'import bcrypt' || fail "Missing python3-bcrypt."
        pvesm path local:iso/privatebox-preflight.iso >/dev/null || fail "Local ISO storage unavailable."
    fi
    report "Plan: verify signed Nano $RELEASE, import isolated VM $VMID on $POOL and update it to $UPDATE. WAN $WAN, LAN vmbr1, start=$START."
}

private_dir() {
    if [[ ! -e "$1" && ! -L "$1" ]]; then mkdir -m 700 "$1"; fi
    [[ -d "$1" && -O "$1" && ! -L "$1" ]] || fail "Unsafe directory $1."
    chmod 700 "$1"
}

init_run() {
    exec 7>/run/privatebox-opnsense.lock
    flock -n 7 || fail "Another firewall deployment is running."
    check_free "$VMID"
    private_dir "$CACHE"
    private_dir "$LOG_DIR"
    WORK=$(mktemp -d "$CACHE/run.XXXXXXXXXX")
    trap cleanup EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP
    # Replace old logs without following links. An occupied ID never reaches here.
    PENDING=$(mktemp "$LOG_DIR/.log.XXXXXXXXXX")
    mv -fT -- "$PENDING" "$LOG"
    PENDING=""
    LOG_READY=true
    rm -f -- "$MARKER"
    report "Deploying $VM_NAME ($VMID) on $POOL from $RELEASE. WAN $WAN, LAN vmbr1."
}

verified() {
    local digest
    digest=$(sha256sum "$1") && [[ "${digest%% *}" == "$2" ]]
}

fetch() {
    local name=$1 expected=$2 file=$CACHE/$1
    if [[ -f "$file" && -O "$file" && ! -L "$file" && $(stat -c '%a:%h' "$file") == 600:1 ]] &&
        verified "$file" "$expected"; then
        report "Verified cached $name."
        return
    fi
    report "Downloading $name from the OPNsense release mirror."
    curl -q --proto '=https' --proto-redir '=https' --location --fail --silent --show-error \
        --connect-timeout 15 --max-time 600 --retry 2 --retry-max-time 1200 \
        --output "$WORK/$name" "$URL/$name" || fail "Image download failed."
    verified "$WORK/$name" "$expected" || fail "$name SHA-256 mismatch."
    mv -fT -- "$WORK/$name" "$file"
}

prepare_image() {
    fetch "$IMAGE.bz2" "$SHA256"
    fetch "$KEY" "$KEY_SHA256"
    fetch "$IMAGE.sig" "$SIG_SHA256"
    openssl base64 -d -in "$CACHE/$IMAGE.sig" -out "$WORK/image.sig"
    bzip2 -dc "$CACHE/$IMAGE.bz2" | dd bs=1M conv=sparse status=none of="$WORK/nano.raw" ||
        fail "Cannot extract Nano image."
    [[ $(stat -c %s "$WORK/nano.raw") == 3221225472 ]] &&
        openssl dgst -sha256 -verify "$CACHE/$KEY" -signature "$WORK/image.sig" "$WORK/nano.raw" ||
        fail "Unexpected Nano image size or signature."
    report "Verified signed OPNsense $RELEASE Nano image."
}

run_pve() {
    if "$QUIET"; then
        "$@" >> "$LOG" 2>&1 || fail "$1 failed. See $LOG."
    else
        "$@" 2>&1 | tee -a "$LOG" || fail "$1 failed. See $LOG."
    fi
}

check_vm() {
    local cfg
    cfg=$(qm config "$VMID") || fail "Cannot inspect VM $VMID."
    grep -Fxq "description: $DESCRIPTION" <<< "$cfg" &&
        grep -Fxq "net0: virtio=$MAC0,$NET0" <<< "$cfg" &&
        grep -Fxq "net1: virtio=$MAC1,$NET1" <<< "$cfg" &&
        [[ $(grep -c '^net[0-9]' <<< "$cfg") == 2 ]] &&
        grep -Fxq 'serial0: socket' <<< "$cfg" &&
        grep -Fxq 'boot: order=scsi0' <<< "$cfg" ||
        fail "Unexpected firewall identity, network or boot configuration."
    if [[ -n "$CDROM" ]]; then
        grep -Fq "ide2: local:iso/$CDROM,media=cdrom" <<< "$cfg" || fail "Wrong seed device."
    elif grep -q 'media=cdrom' <<< "$cfg"; then
        fail "Unexpected CD-ROM."
    fi
}

create_vm() {
    local cfg
    check_free "$VMID"
    DESCRIPTION="PrivateBox-Nano-$RELEASE-${WORK##*/}"
    NET0=link_down=1 NET1=link_down=1
    CREATE_ATTEMPTED=true
    run_pve qm create "$VMID" --name "$VM_NAME" --description "$DESCRIPTION" \
        --memory 4096 --cores 2 --cpu host --bios seabios --serial0 socket --vga serial0 \
        --onboot 0 --startup order=1,up=60 --net0 "virtio,$NET0" --net1 "virtio,$NET1" \
        --scsihw virtio-scsi-pci --scsi0 "$POOL:0,import-from=$WORK/nano.raw" --boot order=scsi0
    cfg=$(qm config "$VMID")
    MAC0=$(awk -F '[=,]' '/^net0: virtio=/{print $2}' <<< "$cfg")
    MAC1=$(awk -F '[=,]' '/^net1: virtio=/{print $2}' <<< "$cfg")
    [[ "$MAC0" =~ ^([[:xdigit:]]{2}:){5}[[:xdigit:]]{2}$ &&
       "$MAC1" =~ ^([[:xdigit:]]{2}:){5}[[:xdigit:]]{2}$ && "$MAC0" != "$MAC1" ]] ||
        fail "Missing or duplicate VM MAC."
    check_vm
    run_pve qm resize "$VMID" scsi0 16G
}

helper() {
    python3 -I "$HELPER" "$1" "$VMID" "$WORK" "${@:2}" || fail "Nano step $1 failed."
}

boot() {
    check_vm
    [[ $(qm status "$VMID") == "status: stopped" ]] || fail "Guest must be stopped."
    run_pve qm start "$VMID" 7>&-
}

shutdown_vm() {
    check_vm
    run_pve qm shutdown "$VMID" --timeout 120
    [[ $(qm status "$VMID") == "status: stopped" ]] || fail "Guest did not shut down."
}

install_seed() {
    local name="privatebox-$VMID-${WORK##*/}.iso" iso
    iso=$(pvesm path "local:iso/$name") || fail "Missing local ISO storage."
    mkdir "$WORK/ufs"
    # The signed raw image is mounted only in a private mount namespace.
    unshare --mount --propagation private bash -ec '
        mount -t ufs -o ro,loop,ufstype=ufs2,nodev,nosuid,noexec "$1/nano.raw" "$1/ufs"
        cp -- "$1/ufs/usr/local/etc/config.xml" "$1/factory.xml"
        umount "$1/ufs"
    ' _ "$WORK" || fail "Cannot read the signed factory settings."
    helper build "$iso"
    check_vm
    run_pve qm set "$VMID" --ide2 "local:iso/$name,media=cdrom"
    # Adding a CD-ROM also appends it to the Proxmox boot order.
    run_pve qm set "$VMID" --boot order=scsi0
    CDROM=$name
    report "Booting offline to import and verify the private seed."
    boot
    helper import "$MAC0" "$MAC1"
    shutdown_vm
    run_pve qm set "$VMID" --delete ide2
    CDROM=""
    check_vm
    rm -- "$iso"
    report "Checking provisioned console, policy and SSH host key offline."
    boot
    helper pin "$MAC0" "$MAC1"
    shutdown_vm
}

gateway() {
    local deadline=$((SECONDS + BOOT_TIMEOUT)) actual
    while (( SECONDS < deadline )); do
        if ping -I vmbr1.20 -c 1 -W 2 "$FIREWALL" >/dev/null 2>&1; then
            actual=$(ip neigh show to "$FIREWALL" dev vmbr1.20 |
                awk '{for (i=1;i<NF;i++) if ($i=="lladdr") print tolower($(i+1))}')
            [[ "$actual" == "${MAC1,,}" ]] || fail "Gateway MAC mismatch. Check for an address conflict."
            check_vm
            return
        fi
        sleep 4
    done
    fail "Services gateway did not become reachable."
}

connect_vm() {
    check_vm
    NET1=bridge=vmbr1
    run_pve qm set "$VMID" --net1 "virtio=$MAC1,$NET1"
    report "Checking authenticated Services access with WAN disconnected."
    boot
    gateway
    helper transition "$API_SCRIPT"
    shutdown_vm
    check_vm
    NET0="bridge=$WAN"
    run_pve qm set "$VMID" --net0 "virtio=$MAC0,$NET0"
    report "Updating the firewall to OPNsense $UPDATE. This takes a few minutes."
    boot
    helper update "$MAC0" "$MAC1" "$UPDATE"
    shutdown_vm
    report "Verifying the update, Trusted SSH policy and the permanent firewall API."
    boot
    helper final "$MAC0" "$MAC1" "$UPDATE"
    gateway
    helper api
    check_lan_disconnected
    report "Configuring DHCP on the six client networks."
    helper dhcp
    report "Configuring encrypted DNS and failover."
    helper dns
    [[ $(qm status "$VMID") == "status: running" ]] || fail "Firewall stopped."
    check_vm
}

main() {
    local arg
    for arg in "$@"; do
        case "$arg" in
            --dry-run) DRY_RUN=true ;;
            --quiet) QUIET=true ;;
            --verbose) QUIET=false ;;
            --help|-h) usage; return ;;
            *) fail "Unknown option $arg." ;;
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
    if ! "$START"; then
        report "VM $VMID staged and stopped. Guest configuration, validation and autostart are disabled."
        return
    fi
    install_seed
    connect_vm
    run_pve qm set "$VMID" --onboot 1
    PENDING=$(mktemp "$LOG_DIR/.complete.XXXXXXXXXX")
    printf 'vmid=%s\nrelease=%s\nsha256=%s\n' "$VMID" "$UPDATE" "$SHA256" > "$PENDING"
    mv -fT -- "$PENDING" "$MARKER"
    PENDING=""
    report "OPNsense VM $VMID verified at https://$FIREWALL. Credentials are private in /etc/privatebox/opnsense."
}

main "$@"
