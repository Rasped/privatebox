#!/bin/bash
# Read-only IPv4 checks from Proxmox or a Trusted client. No SSH or credentials.
set -euo pipefail
export LC_ALL=C

if [[ $# != 0 ]]; then
    echo "Usage: bash tools/validate-dns-stack.sh" >&2
    exit 2
fi
command -v dig >/dev/null || { echo "Install dig (Debian package dnsutils)." >&2; exit 2; }

check_answer() {
    local server=$1 transport=$2 name=$3 expected=$4 response
    local label=tcp
    if [[ "$transport" == notcp ]]; then label=udp; fi
    if ! response=$(dig -r "@$server" -p 53 "+$transport" +ignore +tries=1 +time=3 +noall +comments +answer "$name." A); then
        echo "FAIL $server $label $name (query failed)" >&2
        return 1
    fi
    # A timeout, SERVFAIL or empty answer is not evidence that filtering works.
    if awk -v expected="$expected" '
        /status: NOERROR,/ { ok=1 }
        $3=="IN" && $4=="A" {
            count++
            if (expected=="public") {
                if ($5 ~ /^(0|10|127)\./ || $5 ~ /^(192\.168|169\.254|172\.(1[6-9]|2[0-9]|3[01]))\./) bad=1
            } else if ($5!=expected) bad=1
        }
        END { exit !(ok && count && !bad) }
    ' <<< "$response"; then
        echo "PASS $server $label $name"
        return 0
    fi
    echo "FAIL $server $label $name (expected $expected A record)" >&2
    return 1
}

status=0
for protocol in notcp tcp; do
    check_answer 10.10.20.1 "$protocol" example.com public || status=1
    check_answer 10.10.20.10 "$protocol" example.com public || status=1
    check_answer 10.10.20.10 "$protocol" privatebox.lan 10.10.20.10 || status=1
    check_answer 10.10.20.10 "$protocol" doubleclick.net 0.0.0.0 || status=1
done
exit "$status"
