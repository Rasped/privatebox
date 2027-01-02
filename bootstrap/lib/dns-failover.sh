#!/bin/sh
# PrivateBox DNS failover. Installed on OPNsense as an rc.syshook.d start script.
# While AdGuard does not answer, its address is listed in an external firewall alias.
# A destination NAT rule redirects client DNS for addresses in that alias to Unbound.
# The alias is empty after a firewall boot. Nothing here changes the saved configuration.

ADGUARD=${PRIVATEBOX_ADGUARD:-10.10.20.10}
TABLE=privatebox_dns_failover
PIDFILE=/var/run/privatebox-dns-failover.pid

# A name AdGuard answers itself, so an internet outage never triggers failover.
healthy() {
    host -W 2 -R 1 -t A privatebox.lan "$ADGUARD" 2>/dev/null | grep -qx "privatebox.lan has address $ADGUARD"
}

listed() {
    pfctl -q -t "$TABLE" -T show 2>/dev/null | grep -q .
}

watch() {
    bad=0
    good=0
    while :; do
        if healthy; then
            bad=0
            good=$((good + 1))
            if [ "$good" -ge 3 ] && listed; then
                pfctl -q -t "$TABLE" -T flush &&
                    logger -t privatebox-dns "AdGuard answers again. Client DNS returns to AdGuard."
            fi
        else
            good=0
            bad=$((bad + 1))
            if [ "$bad" -ge 2 ] && ! listed; then
                pfctl -q -t "$TABLE" -T add "$ADGUARD" 2>/dev/null &&
                    logger -t privatebox-dns "AdGuard does not answer. Unbound now serves client DNS."
            fi
        fi
        # Confirm a change quickly. Otherwise check every ten seconds.
        if [ "$bad" -eq 1 ] || { [ "$good" -gt 0 ] && [ "$good" -lt 3 ]; }; then
            sleep 3
        else
            sleep 10
        fi
    done
}

case "${1:-start}" in
    watch) watch ;;
    start)
        # daemon detaches, refuses a second copy and restarts the loop if it exits.
        /usr/sbin/daemon -f -r -R 5 -P "$PIDFILE" "$0" watch
        ;;
    *) echo "Usage: $0 [start|watch]" >&2; exit 2 ;;
esac
