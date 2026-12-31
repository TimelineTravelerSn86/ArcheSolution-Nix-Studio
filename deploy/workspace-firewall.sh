#!/bin/sh
# Keeps sandboxes away from this machine, cloud metadata endpoints, and private networks.
# Run as root after Docker starts (rules are lost on reboot). For rootful Docker.
#
# Usage:
#   deploy/workspace-firewall.sh           # apply rules idempotently
#   deploy/workspace-firewall.sh --status  # inspect active rules
#   deploy/workspace-firewall.sh --remove  # remove rules installed by this script
set -eu

BRIDGE="${NIXWS_BRIDGE:-nixws0}"
MODE="${1:-apply}"

IPV4_BLOCKED="
127.0.0.0/8
10.0.0.0/8
172.16.0.0/12
192.168.0.0/16
169.254.169.254/32
169.254.0.0/16
100.64.0.0/10
224.0.0.0/4
"

IPV6_BLOCKED="
::1/128
fc00::/7
fe80::/10
ff00::/8
"

apply_v4() {
    rule() { iptables -C "$@" 2>/dev/null || iptables -I "$@"; }
    for net in $IPV4_BLOCKED; do
        rule DOCKER-USER -i "$BRIDGE" -d "$net" -j DROP
    done
    rule DOCKER-USER -i "$BRIDGE" -p tcp --dport 25 -j DROP # no outbound SMTP spam
    rule INPUT -i "$BRIDGE" -j DROP
}

remove_v4() {
    del() { while iptables -C "$@" 2>/dev/null; do iptables -D "$@"; done; }
    for net in $IPV4_BLOCKED; do
        del DOCKER-USER -i "$BRIDGE" -d "$net" -j DROP
    done
    del DOCKER-USER -i "$BRIDGE" -p tcp --dport 25 -j DROP
    del INPUT -i "$BRIDGE" -j DROP
}

apply_v6() {
    command -v ip6tables >/dev/null 2>&1 || return 0
    rule6() { ip6tables -C "$@" 2>/dev/null || ip6tables -I "$@"; }
    for net in $IPV6_BLOCKED; do
        rule6 DOCKER-USER -i "$BRIDGE" -d "$net" -j DROP 2>/dev/null || true
    done
    rule6 DOCKER-USER -i "$BRIDGE" -p tcp --dport 25 -j DROP 2>/dev/null || true
    rule6 INPUT -i "$BRIDGE" -j DROP 2>/dev/null || true
}

remove_v6() {
    command -v ip6tables >/dev/null 2>&1 || return 0
    del6() { while ip6tables -C "$@" 2>/dev/null; do ip6tables -D "$@"; done; }
    for net in $IPV6_BLOCKED; do
        del6 DOCKER-USER -i "$BRIDGE" -d "$net" -j DROP 2>/dev/null || true
    done
    del6 DOCKER-USER -i "$BRIDGE" -p tcp --dport 25 -j DROP 2>/dev/null || true
    del6 INPUT -i "$BRIDGE" -j DROP 2>/dev/null || true
}

case "$MODE" in
    apply)
        apply_v4
        apply_v6
        echo "nixws firewall rules applied on $BRIDGE"
        ;;
    --remove|remove)
        remove_v4
        remove_v6
        echo "nixws firewall rules removed from $BRIDGE"
        ;;
    --status|status)
        iptables -S DOCKER-USER | grep "$BRIDGE" || echo "(no DOCKER-USER v4 rules for $BRIDGE)"
        iptables -S INPUT | grep "$BRIDGE" || echo "(no INPUT v4 rules for $BRIDGE)"
        if command -v ip6tables >/dev/null 2>&1; then
            ip6tables -S DOCKER-USER 2>/dev/null | grep "$BRIDGE" || true
            ip6tables -S INPUT 2>/dev/null | grep "$BRIDGE" || true
        fi
        ;;
    *)
        echo "usage: $0 [apply|--status|--remove]" >&2
        exit 2
        ;;
esac
