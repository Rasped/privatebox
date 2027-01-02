#!/bin/bash
# Phase 4. One-time setup on the Debian management VM, launched by systemd.
set -euo pipefail
export LC_ALL=C
umask 077

readonly CONFIG=/etc/privatebox/config.env CERTS=/etc/privatebox/certs
readonly API_LIB=/usr/local/lib/semaphore-api.sh CREDENTIALS=/root/.credentials
readonly MARKER=/etc/privatebox-install-complete LOG_FILE=/var/log/privatebox-guest-setup.log
readonly BASE=/opt/semaphore UNIT=/etc/containers/systemd/semaphore.container
# Update the release, manifest digest, setup answers and build revision together.
readonly RELEASE=2.20.26
readonly DIGEST=sha256:354676eb4ccf7e0cf136a68bbe59d1bce1dce63d286af84cb212177eecb6e33e
readonly IMAGE="localhost/semaphore-proxmox:$RELEASE-1"
readonly READY_TIMEOUT=120
readonly PLAYBOOK_COMMIT="facef6efba519a7c79ae418cf6a41385f7f8c241"
readonly PLAYBOOK_SOURCE="https://github.com/Rasped/privatebox.git"
# A missing Git rewrite must fail closed instead of downloading a moving branch.
readonly PRIVATEBOX_GIT_URL="https://privatebox.invalid/playbooks.git"
readonly LOCAL_PACK=/run/privatebox-playbooks.pack
local_commit=""
DRY_RUN=false
WORK=""
PENDING=""
PHASE=preflight

fail() {
    printf 'Guest setup failed: %s\n' "$1" >&2
    exit 1
}

progress() {
    PHASE=$1
    printf '[%(%F %T)T] %s\n' -1 "$PHASE"
    printf 'PROGRESS:%s\n' "$PHASE" >> "$MARKER"
}

cleanup() {
    local status=$?
    trap - EXIT
    set +e
    if [[ -n "$WORK" ]]; then rm -rf -- "$WORK"; fi
    if [[ -n "$PENDING" ]]; then rm -f -- "$PENDING"; fi
    if (( status != 0 )); then
        printf 'Guest setup stopped during %s. Inspect %s and the systemd journal.\n' "$PHASE" "$LOG_FILE" >&2
        printf 'ERROR\n' >> "$MARKER"
    fi
    exit "$status"
}

private_file() {
    [[ -s "$1" && -f "$1" && ! -L "$1" && -O "$1" && $(stat -c '%a:%h' "$1") == 600:1 ]]
}

check_fresh() {
    local path
    for path in "$BASE" "$UNIT" /etc/systemd/system/semaphore{,-image-update}.service \
        /etc/systemd/system/semaphore-image-update.timer "$CREDENTIALS"/semaphore_vm_key{,.pub}; do
        [[ ! -e "$path" && ! -L "$path" ]] || fail "Existing installation or partial setup at $path. Inspect it before recovery."
    done
    if [[ -e "$MARKER" || -L "$MARKER" ]]; then
        [[ -f "$MARKER" && -O "$MARKER" && ! -L "$MARKER" && $(stat -c %h "$MARKER") == 1 ]] ||
            fail "Unsafe progress marker."
        ! grep -Fxq SUCCESS "$MARKER" || fail "Guest setup already completed."
    fi
    if [[ -e "$LOG_FILE" || -L "$LOG_FILE" ]]; then
        [[ -f "$LOG_FILE" && -O "$LOG_FILE" && ! -L "$LOG_FILE" && $(stat -c %h "$LOG_FILE") == 1 ]] ||
            fail "Unsafe guest log."
    fi
}

check_inputs() {
    local file name line value
    local -A fields=()
    for file in "$CONFIG" "$API_LIB" "$CREDENTIALS/proxmox_ssh_key"; do
        private_file "$file" || fail "Missing or unsafe private file $file."
    done
    [[ -d /home/debian && ! -L /home/debian && ! -L /home/debian/.ssh &&
        ! -L /home/debian/.ssh/authorized_keys ]] || fail "Check the Debian administrator's SSH directory."
    [[ ! -L "$CERTS" && -f "$CERTS/privatebox.crt" && ! -L "$CERTS/privatebox.crt" &&
        -f "$CERTS/privatebox.key" && ! -L "$CERTS/privatebox.key" &&
        $(stat -c '%u:%a:%h' "$CERTS/privatebox.key") == 1001:400:1 ]] ||
        fail "Expected the TLS certificate and UID 1001 private key from VM provisioning."
    bash -n "$API_LIB" || fail "Invalid Semaphore API library."
    # create-vm writes simple, backslash-quoted Bash words. Never run this file.
    while IFS= read -r line || [[ -n "$line" ]]; do
        name=${line%%=*}
        [[ "$name" =~ ^[A-Z][A-Z0-9_]*$ && "$line" == *=* && ! -v "fields[$name]" ]] ||
            fail "Invalid or duplicate guest setting."
        # shellcheck disable=SC2162
        IFS= read value <<< "${line#*=}" || fail "Invalid guest setting."
        [[ "$value" =~ ^[a-zA-Z0-9_.@*+=!/-]+$ ]] || fail "Invalid value for $name."
        fields[$name]=$value
    done < "$CONFIG"
    if [[ -v 'fields[LOCAL_PLAYBOOK_COMMIT]' ]]; then
        local_commit=${fields[LOCAL_PLAYBOOK_COMMIT]}
        [[ "$local_commit" =~ ^[0-9a-f]{40}$ ]] && private_file "$LOCAL_PACK" ||
            fail "Invalid local commit or missing private playbook pack."
    fi
    for name in VM_USERNAME STATIC_IP ADMIN_PASSWORD SERVICES_PASSWORD PROXMOX_TOKEN_ID \
        PROXMOX_TOKEN_SECRET PROXMOX_API_HOST PROXMOX_NODE; do
        [[ -n "${fields[$name]:-}" ]] || fail "Missing guest setting $name."
        printf -v "$name" '%s' "${fields[$name]}"
    done
    export -n ADMIN_PASSWORD SERVICES_PASSWORD PROXMOX_TOKEN_SECRET
    [[ "$VM_USERNAME" == debian && "$STATIC_IP" == 10.10.20.10 && "$PROXMOX_API_HOST" == 10.10.20.20 &&
        "$ADMIN_PASSWORD" != "$SERVICES_PASSWORD" && "$PROXMOX_TOKEN_ID" == 'automation@pve!ansible' &&
        -f /etc/privatebox-proxmox-host && $(</etc/privatebox-proxmox-host) == "$PROXMOX_API_HOST" ]] ||
        fail "Guest identity, credentials or Proxmox inventory do not match host preparation."
}

init_run() {
    exec 7>/run/privatebox-guest-setup.lock
    flock -n 7 || fail "Guest setup is already running."
    check_fresh
    # The unprivileged Debian account reads only the progress marker.
    : > "$MARKER"
    chmod 644 "$MARKER"
    trap cleanup EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP
    : >> "$LOG_FILE"
    chmod 600 "$LOG_FILE"
    # Keep package and API output in the private guest log, away from the journal.
    exec >> "$LOG_FILE" 2>&1
    progress "Validating guest configuration"
}

install_packages() (
    umask 022
    export DEBIAN_FRONTEND=noninteractive
    local -a apt=(apt-get -o Acquire::Retries=3 -o Acquire::http::Timeout=30 -o DPkg::Lock::Timeout=120)
    "${apt[@]}" -o APT::Update::Error-Mode=any update || fail "APT index refresh failed."
    "${apt[@]}" -y upgrade || fail "Debian package upgrade failed."
    "${apt[@]}" -y install curl wget ca-certificates gnupg lsb-release jq git openssl \
        podman buildah skopeo openssh-client qemu-guest-agent || fail "Package installation failed."
)

check_tls() {
    local a b
    a=$(openssl pkey -in "$CERTS/privatebox.key" -passin pass: -pubout) || fail "Unreadable TLS key."
    b=$(openssl x509 -in "$CERTS/privatebox.crt" -noout -pubkey) || fail "Unreadable certificate."
    [[ "$a" == "$b" ]] && openssl x509 -in "$CERTS/privatebox.crt" -noout -checkend 0 >/dev/null ||
        fail "TLS certificate expired or mismatched."
}

build_image() {
    progress "Building Semaphore $RELEASE"
    # Keep the build context separate from all credentials, databases and project files.
    mkdir "$WORK/build"
    cat > "$WORK/build/Containerfile" <<EOF
FROM docker.io/semaphoreui/semaphore@$DIGEST
USER root
RUN printf '%s\n' 'proxmoxer==2.3.0 --hash=sha256:1c03445e95cf9c53b6e50614dbaf561e0e1eb3ec878cf45ddde4bc4421c56743' > /tmp/requirements.txt && \\
    python3 -m pip install --no-cache-dir --no-deps --only-binary=:all: --require-hashes -r /tmp/requirements.txt && \\
    rm /tmp/requirements.txt
USER 1001
RUN python3 -c 'import proxmoxer, requests' && ansible --version
EOF
    podman build --pull=missing --tag "$IMAGE" "$WORK/build" || fail "Semaphore image build failed."
}

fetch_playbooks() {
    GIT_TERMINAL_PROMPT=0 timeout -k 10 180 git -C "$1" fetch --no-tags --depth=1 \
        "$PLAYBOOK_SOURCE" "$PLAYBOOK_COMMIT"
}

stage_playbooks() {
    local repo="$1/playbooks.git" revision="${local_commit:-$PLAYBOOK_COMMIT}"
    progress "Staging PrivateBox playbooks $revision"
    [[ "$revision" =~ ^[0-9a-f]{40}$ ]] || fail "Invalid playbook commit."
    git init --quiet --bare -b main "$repo"
    if [[ -n "$local_commit" ]]; then
        git -C "$repo" index-pack --stdin < "$LOCAL_PACK" || fail "Invalid local playbook pack."
        printf '%s\n' "$revision" > "$repo/shallow"
    else
        fetch_playbooks "$repo" || fail "Cannot fetch the pinned playbook commit."
        [[ $(git -C "$repo" rev-parse --verify 'FETCH_HEAD^{commit}') == "$revision" ]] ||
            fail "Fetched playbooks do not match the pinned commit."
    fi
    git -C "$repo" update-ref refs/heads/main "$revision"
    if [[ -n "$local_commit" ]]; then
        git -C "$repo" fsck --full || fail "Incomplete local playbook commit."
        rm -- "$LOCAL_PACK"
    fi
    chown -R 1001:0 "$repo"
    # Semaphore's Git subprocess reads the container's system configuration.
    # Scope the rewrite to PrivateBox so other Semaphore projects keep working.
    cat > "$1/playbooks.gitconfig" <<EOF
[url "file:///playbooks.git"]
    insteadOf = $PRIVATEBOX_GIT_URL
EOF
    chmod 644 "$1/playbooks.gitconfig"
}

initialize_semaphore() {
    local stage="$WORK/state" config
    mkdir "$stage"
    stage_playbooks "$stage"
    progress "Initializing SQLite and the Semaphore administrator"
    install -d -m 700 -o 1001 -g 0 "$stage"/{data,config,projects,ansible}
    # Match the pinned server-wrapper's setup prompts: SQLite, paths, optional
    # integrations disabled, then the administrator. Setup can print secrets.
    printf '%s\n' 4 /var/lib/semaphore/database.sqlite /tmp/semaphore '' no no no no no no \
        /etc/semaphore admin admin@privatebox.local Administrator "$SERVICES_PASSWORD" |
        timeout -k 10 120 podman run --rm -i --pull=never --network=none --log-driver=none \
            -v "$stage/config:/etc/semaphore:Z" -v "$stage/data:/var/lib/semaphore:Z" \
            "$IMAGE" /usr/local/bin/semaphore setup - >/dev/null 2>&1 ||
        fail "Semaphore setup failed. Verify the pinned image and CLI prompts."
    config="$stage/config/config.json"
    [[ -s "$config" && ! -L "$config" && -s "$stage/data/database.sqlite" && ! -L "$stage/data/database.sqlite" ]] ||
        fail "Semaphore did not create its configuration and SQLite database."
    # Preserve the keys generated by Semaphore. Never regenerate keys on a rerun.
    jq -e '
        select(.dialect == "sqlite" and .sqlite.host == "/var/lib/semaphore/database.sqlite")
        | select([.cookie_hash, .cookie_encryption, .access_key_encryption] |
            all(type == "string" and test("^[A-Za-z0-9+/]{43}=$")) and (unique | length == 3))
        | .port = ":3000" | .interface = ""
        | .tls = {enabled:true, cert_file:"/certs/privatebox.crt", key_file:"/certs/privatebox.key"}
        | .password_login_disable = false | .non_admin_can_create_project = false
    ' "$config" > "$WORK/config.json" || fail "Unexpected Semaphore database or encryption settings."
    install -m 600 -o 1001 -g 0 "$WORK/config.json" "$config"
    chmod 600 "$stage/data/database.sqlite"
    install -m 644 "$WORK/build/Containerfile" "$stage/Containerfile"
    mv -Tn "$stage" "$BASE"
    [[ ! -e "$stage" ]] || fail "Semaphore state appeared during installation. Preserved existing files."
}

install_unit() {
    progress "Installing the Semaphore Quadlet"
    mkdir -p "$(dirname "$UNIT")"
    PENDING=$(mktemp "$UNIT.XXXXXXXX")
    cat > "$PENDING" <<EOF
[Unit]
Description=PrivateBox Semaphore
Wants=network-online.target
After=network-online.target

[Container]
Image=$IMAGE
Pull=never
ContainerName=semaphore
Volume=$BASE/playbooks.git:/playbooks.git:ro,Z
Volume=$BASE/playbooks.gitconfig:/etc/gitconfig:ro,Z
Volume=$BASE/data:/var/lib/semaphore:Z
Volume=$BASE/config:/etc/semaphore:ro,Z
Volume=$BASE/projects:/projects:Z
Volume=$BASE/ansible:/home/semaphore/.ansible:Z
Volume=$CERTS:/certs:ro,z
PublishPort=2443:3000
Environment=TZ=UTC
Exec=/usr/local/bin/semaphore server --config=/etc/semaphore/config.json
HealthCmd=curl -fsS --noproxy '*' --cacert /certs/privatebox.crt --resolve privatebox.lan:3000:127.0.0.1 --max-time 5 https://privatebox.lan:3000/api/ping
HealthInterval=30s
HealthRetries=3
HealthStartPeriod=60s
HealthTimeout=10s

[Service]
Restart=always
RestartSec=5
TimeoutStartSec=300

[Install]
WantedBy=multi-user.target
EOF
    chmod 644 "$PENDING"
    mv -Tn "$PENDING" "$UNIT"
    [[ ! -e "$PENDING" ]] || fail "An existing Semaphore Quadlet was preserved."
    PENDING=""
    systemctl daemon-reload || fail "Quadlet reload failed."
}

api_ready() {
    local status
    systemctl is-active --quiet semaphore.service &&
        status=$(curl -q --silent --fail --noproxy '*' --cacert "$CERTS/privatebox.crt" \
            --resolve privatebox.lan:2443:127.0.0.1 --connect-timeout 2 --max-time 5 \
            --output /dev/null --write-out '%{http_code}' https://privatebox.lan:2443/api/ping) &&
        [[ "$status" == 200 ]]
}

start_semaphore() {
    local deadline
    progress "Starting Semaphore and checking HTTPS"
    systemctl start semaphore.service || fail "Cannot start semaphore.service."
    deadline=$((SECONDS + READY_TIMEOUT))
    while (( SECONDS < deadline )); do
        if api_ready; then return; fi
        sleep 2
    done
    fail "Semaphore HTTPS readiness timed out. Check journalctl -u semaphore.service and the guest certificate."
}

configure_projects() {
    progress "Configuring Semaphore projects and deploying services"
    # shellcheck source=lib/semaphore-api.sh
    source "$API_LIB"
    generate_vm_ssh_key_pair || fail "Could not create the management SSH key."
    private_file "$CREDENTIALS/semaphore_vm_key" || fail "Missing management SSH key."
    create_default_projects || fail "Semaphore project or service setup failed."
    # The API helper removes the temporary key only after a successful upload.
    [[ ! -e "$CREDENTIALS/proxmox_ssh_key" ]] || fail "Proxmox key upload was not confirmed. Temporary key retained."
    api_ready || fail "Semaphore is unavailable after service deployment."
}

main() {
    local suite
    case "${1:-}" in
        --help|-h)
            printf 'Usage: bash setup-guest.sh [--dry-run]\nRun once on the newly provisioned Debian management VM.\n'
            return ;;
        --dry-run) DRY_RUN=true ;;
        "") ;;
        *) fail "Unknown option." ;;
    esac
    (( $# <= 1 )) || fail "Unexpected arguments."
    [[ $EUID -eq 0 && -d /run/systemd/system ]] || fail "Run as root on the management VM with systemd."
    # shellcheck disable=SC1091
    suite=$(source /etc/os-release && printf '%s' "${VERSION_CODENAME:-}")
    [[ "$suite" == trixie && $(dpkg --print-architecture) == amd64 ]] || fail "Expected Debian 13 Trixie on amd64."
    if "$DRY_RUN"; then
        check_fresh
        check_inputs
        printf 'Plan: install Debian packages, build Semaphore %s, initialize SQLite and deploy the PrivateBox project.\n' "$RELEASE"
        printf 'No changes made. Image, TLS and service checks run during installation.\n'
        return
    fi

    init_run
    check_inputs
    progress "Updating Debian and installing guest packages"
    install_packages
    check_tls
    # The virtio port already exists when Debian installs the static unit.
    # Start it now so Proxmox can manage the guest before its first reboot.
    systemctl start qemu-guest-agent.service || fail "Cannot start the QEMU guest agent."
    systemctl enable --now podman.socket || fail "Cannot activate the Podman socket for Portainer."
    mkdir -p /opt
    WORK=$(mktemp -d /opt/.privatebox-setup.XXXXXXXXXX)
    build_image
    initialize_semaphore
    install_unit
    start_semaphore
    configure_projects
    printf 'Guest setup complete. Semaphore %s is at https://%s:2443\n' "$RELEASE" "$STATIC_IP"
    printf 'SUCCESS\n' >> "$MARKER"
}

main "$@"
