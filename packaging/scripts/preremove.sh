#!/bin/sh
# Debian passes "remove" or "upgrade"; RPM passes how many versions remain.
set -e

case "$1" in
    remove | 0)
        if [ -d /run/systemd/system ]; then
            systemctl disable --now mintweir.service mintweir.socket || true
            # Proxies of the people who are signed in. Their files stay.
            for user in $(systemctl list-units --state=active --plain --no-legend 'user@*.service' |
                sed -n 's/^user@\([0-9]*\)\.service.*/\1/p'); do
                timeout 30 systemctl --user --machine="$user@.host" \
                    disable --now mintweir.service mintweir.socket 2>/dev/null || true
            done
        fi
        ;;
esac
