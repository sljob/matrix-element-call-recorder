#!/usr/bin/env bash
set -Eeuo pipefail

# Restrict SSH and dedicated administration ports. Public Matrix, Nextcloud
# and LiveKit/TURN media ports must remain reachable by clients and anonymous
# webinar guests.
#
# Reads configuration from an external answers file (KEY=VALUE), e.g.:
#   bash configure-iptables.sh /root/answers-companions.conf
LIB_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/lib"
# shellcheck source=lib/answers.sh
source "$LIB_DIR/answers.sh"

ANSWERS_FILE="${1:-/root/answers-companions.conf}"
load_answers "$ANSWERS_FILE"

require_keys ALLOW_IPS SSH_PORT ADMIN_TCP

ALLOW_IPS="${ALLOW_IPS:-203.0.113.0/24}"
SSH_PORT="${SSH_PORT:-22}"
ADMIN_TCP="${ADMIN_TCP:-9090,9443}"

[[ $EUID -eq 0 ]] || { echo 'Run as root.' >&2; exit 1; }
command -v iptables >/dev/null || { echo 'iptables is required.' >&2; exit 1; }

iptables -N KPF_ALLOW 2>/dev/null || true
iptables -F KPF_ALLOW
for ip in $ALLOW_IPS; do iptables -A KPF_ALLOW -s "$ip" -j ACCEPT; done
iptables -A KPF_ALLOW -j RETURN

iptables -C INPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT 2>/dev/null \
    || iptables -I INPUT 1 -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
iptables -C INPUT -i lo -j ACCEPT 2>/dev/null || iptables -I INPUT 2 -i lo -j ACCEPT
iptables -C INPUT -p tcp --dport "$SSH_PORT" -j KPF_ALLOW 2>/dev/null \
    || iptables -A INPUT -p tcp --dport "$SSH_PORT" -j KPF_ALLOW
for port in ${ADMIN_TCP//,/ }; do
    iptables -C INPUT -p tcp --dport "$port" -j KPF_ALLOW 2>/dev/null \
        || iptables -A INPUT -p tcp --dport "$port" -j KPF_ALLOW
done

# Docker-published ports bypass the INPUT chain, so enforce ALLOW_IPS here too:
#   * public media/service ports stay open for everyone;
#   * admin ports are reachable only from ALLOW_IPS.
iptables -C DOCKER-USER -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT 2>/dev/null \
    || iptables -I DOCKER-USER 1 -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
for port in 80 443 8448 7881; do
    iptables -C DOCKER-USER -p tcp --dport "$port" -j ACCEPT 2>/dev/null \
        || iptables -A DOCKER-USER -p tcp --dport "$port" -j ACCEPT
done
for port in 7882 3479 5350; do
    iptables -C DOCKER-USER -p udp --dport "$port" -j ACCEPT 2>/dev/null \
        || iptables -A DOCKER-USER -p udp --dport "$port" -j ACCEPT
done
iptables -C DOCKER-USER -p udp --dport 30000:30020 -j ACCEPT 2>/dev/null \
    || iptables -A DOCKER-USER -p udp --dport 30000:30020 -j ACCEPT
for ip in $ALLOW_IPS; do
    iptables -C DOCKER-USER -p tcp -s "$ip" --dport "$SSH_PORT" -j ACCEPT 2>/dev/null \
        || iptables -A DOCKER-USER -p tcp -s "$ip" --dport "$SSH_PORT" -j ACCEPT
    for port in ${ADMIN_TCP//,/ }; do
        iptables -C DOCKER-USER -p tcp -s "$ip" --dport "$port" -j ACCEPT 2>/dev/null \
            || iptables -A DOCKER-USER -p tcp -s "$ip" --dport "$port" -j ACCEPT
    done
done
iptables -C DOCKER-USER -j RETURN 2>/dev/null || iptables -A DOCKER-USER -j RETURN

# Persist the ruleset for the next boot; the directory may not exist yet.
mkdir -p /etc/iptables
iptables-save > /etc/iptables/rules.v4
echo 'Rules applied. Test a new SSH session before closing the current one.'
