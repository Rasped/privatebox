#!/bin/bash
#
# Validate the Nano installer from a complete repository checkout.
#

cd "$(dirname "${BASH_SOURCE[0]}")" || exit 1
echo "Validating bootstrap files..."
echo ""

# Check required files exist
REQUIRED_FILES=(
    "bootstrap.sh"
    "prepare-host.sh"
    "deploy-opnsense.sh"
    "create-vm.sh"
    "setup-guest.sh"
    "verify-install.sh"
    "proxmox-optimize.sh"
    "lib/pve_repositories.py"
    "lib/password-generator.sh"
    "lib/phonetic-words.txt"
    "lib/semaphore-api.sh"
    "lib/opnsense_nano.py"
    "lib/dns-failover.sh"
    "../ansible/files/opnsense/create-apikey.php"
)

MISSING=0
for file in "${REQUIRED_FILES[@]}"; do
    if [[ -s "$file" && -f "$file" ]]; then
        echo "✓ Found: $file"
    else
        echo "✗ Missing: $file"
        MISSING=$((MISSING + 1))
    fi
done

echo ""

# Check for API integration in files
echo "Checking API integration..."

# Verify the dedicated Semaphore key and guest library handoff.
if grep -q 'privatebox-semaphore-' create-vm.sh && \
   grep -q '/root/.credentials/proxmox_ssh_key' create-vm.sh && \
   grep -q '/usr/local/lib/semaphore-api.sh' create-vm.sh; then
    echo "✓ create-vm.sh provisions a Semaphore key and API library"
else
    echo "✗ create-vm.sh missing SSH key or API library inclusion"
    MISSING=$((MISSING + 1))
fi

# Check setup-guest.sh has API configuration
if grep -q "create_default_projects" setup-guest.sh && \
   grep -q "generate_vm_ssh_key_pair" setup-guest.sh; then
    echo "✓ setup-guest.sh has API configuration"
else
    echo "✗ setup-guest.sh missing API configuration"
    MISSING=$((MISSING + 1))
fi

# Check verify-install.sh has API verification
if grep -q "Semaphore API" verify-install.sh && \
   grep -q "PrivateBox project" verify-install.sh; then
    echo "✓ verify-install.sh has API verification"
else
    echo "✗ verify-install.sh missing API verification"
    MISSING=$((MISSING + 1))
fi

# Check semaphore-api.sh has embedded logging
if grep -q "^log_info()" lib/semaphore-api.sh && \
   grep -q "^log_error()" lib/semaphore-api.sh; then
    echo "✓ semaphore-api.sh has embedded logging functions"
else
    echo "✗ semaphore-api.sh missing embedded logging"
    MISSING=$((MISSING + 1))
fi

echo ""

# Summary
if [[ $MISSING -eq 0 ]]; then
    echo "Installer file checks passed. For a host preview, run bash quickstart.sh --dry-run from the repository root on Proxmox."
else
    echo "❌ Found $MISSING issues. Please fix before testing."
    exit 1
fi
