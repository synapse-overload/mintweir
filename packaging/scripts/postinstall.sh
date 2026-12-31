#!/bin/sh
# Runs after an installation and after an upgrade, for the deb and for the RPM.
set -e

state=/var/lib/mintweir

systemd-sysusers mintweir.conf
# Up to 0.4.0 the configuration belonged to root. The groups, through which the
# service and its users read it, stay the same, so a running service does not notice.
# Only while the directory is still root's: later, others could put files there. It
# comes last, so that an interrupted change is repeated.
if [ -d "$state/.secrets" ] && [ "$(stat -c %U "$state/.secrets")" = root ]; then
    find "$state/.local" -maxdepth 1 -type f -user root -exec chown mintweir-admin {} +
    for part in .local/foundry-deployments .local/foundry-firewall .secrets; do
        [ ! -d "$state/$part" ] || chown -Rh --from=root mintweir-admin "$state/$part"
    done
fi
systemd-tmpfiles --create mintweir.conf

# A container has no running systemd; "setup" starts nothing there either.
if [ -d /run/systemd/system ]; then
    systemctl daemon-reload
    # Only a service that is already running gets the new version. A new
    # installation has nothing to serve before "mintweir setup".
    MINTWEIR_STATE_DIR="$state" \
        /usr/lib/mintweir/bin/python3 -I -m mintweir.proxy.service ||
        echo "The service was not restarted. Run 'sudo mintweir setup'."

    # People who are signed in may run a proxy of their own. Only a running one is
    # restarted, and nobody waits for it. Others get the new version when they sign in.
    for user in $(systemctl list-units --state=active --plain --no-legend 'user@*.service' |
        sed -n 's/^user@\([0-9]*\)\.service.*/\1/p'); do
        timeout 30 systemctl --user --machine="$user@.host" --no-block \
            try-restart mintweir.service 2>/dev/null ||
            echo "If user $user runs a proxy: 'mintweir service restart' gives it this version."
    done
else
    echo "systemd is not running; start the proxy with 'mintweir start'."
fi

if [ ! -e "$state/.secrets/foundry.json" ]; then
    echo "Run 'mintweir setup' for a proxy of your own, or 'sudo mintweir setup' for"
    echo "one that this machine shares."
fi
