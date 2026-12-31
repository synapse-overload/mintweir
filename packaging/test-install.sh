#!/bin/sh
# Install the packages on this machine, use them, and remove them again.
#
# Run as root on a disposable system, such as a container. Give it the
# directory with the packages. It uses a made-up key and never contacts Azure.
# A second directory, with packages of an earlier version, is installed and set up
# first, to test the upgrade from it.
set -eu

packages=$1
previous=${2:-}
state=/var/lib/mintweir
work=$(mktemp -d)
chmod 755 "$work"

say() { printf '\n== %s\n' "$*"; }
fail() { echo "FAILED: $*" >&2; exit 1; }
as() { user=$1; shift; runuser -u "$user" -- "$@"; }
# In the session of a user, whose own systemd can then be reached.
session() { user=$1; shift; as "$user" env XDG_RUNTIME_DIR="/run/user/$(id -u "$user")" "$@"; }
refused() { if "$@" >"$work/refused" 2>&1; then fail "was allowed: $*"; fi; }
with_systemd() { [ -d /run/systemd/system ]; }

# Try to listen on a proxy's port, as a program that wants to receive the clients'
# keys would.
take_port() {
    as stranger /usr/lib/mintweir/bin/python3 -I -c '
import socket, sys
with socket.socket() as thief:
    thief.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    thief.bind(("127.0.0.1", int(sys.argv[1])))
    thief.listen()' "${1:-4100}"
}

# POST to a route of the proxy as a member of the group; prints the status.
post_as_member() {
    as member /usr/lib/mintweir/bin/python3 -I -c '
import sys, urllib.error, urllib.request
key = open("/var/lib/mintweir/.secrets/proxy.key").read().strip()
request = urllib.request.Request(
    "http://127.0.0.1:4100" + sys.argv[1], data=b"{}",
    headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
)
try:
    print(urllib.request.urlopen(request, timeout=30).status)
except urllib.error.HTTPError as error:
    print(error.code)' "$1"
}

if command -v apt-get >/dev/null; then
    export DEBIAN_FRONTEND=noninteractive
    architecture=$(dpkg --print-architecture)
    install() { apt-get install -qq -y --reinstall "${1:-$packages}"/*_"$architecture".deb >/dev/null; }
    remove() { apt-get remove -qq -y mintweir >/dev/null; }
    apt-get update -qq
elif command -v zypper >/dev/null; then
    architecture=$(uname -m)
    install() {
        zypper --quiet --non-interactive install --force --allow-unsigned-rpm \
            "${1:-$packages}"/*."$architecture".rpm >/dev/null
    }
    remove() { zypper --quiet --non-interactive remove mintweir >/dev/null; }
else
    architecture=$(uname -m)
    install() {
        action=install
        ! rpm -q mintweir >/dev/null || action=reinstall
        dnf -q -y "$action" "${1:-$packages}"/*."$architecture".rpm >/dev/null
    }
    remove() { dnf -q -y remove mintweir >/dev/null; }
    command -v runuser >/dev/null || dnf -q -y install util-linux >/dev/null
fi

wait_until_ready() {
    waited=0
    until mintweir check >/dev/null 2>&1; do
        waited=$((waited + 1))
        if [ "$waited" -ge 90 ]; then
            mintweir check >&2 || true
            [ ! -e "$work/log" ] || tail -n 50 "$work/log" >&2
            fail "the proxy did not become ready"
        fi
        sleep 1
    done
}

echo made-up-key >"$work/key"
chmod 600 "$work/key"
cat >"$work/snapshot.json" <<JSON
{"schema": 3, "endpoint": "https://my-foundry.openai.azure.com/openai/v1",
 "account": "elsewhere", "synced_at": "$(date -u +%Y-%m-%dT%H:%M:%S+00:00)",
 "deployments": {"astra": {"name": "astra", "state": "Succeeded",
  "model": "gpt-6.2-astra", "format": "OpenAI", "responses": true,
  "limits": {"tpm": 1000}}}}
JSON
set_up() {
    mintweir setup --endpoint https://my-foundry.openai.azure.com \
        --key-file "$work/key" --snapshot "$work/snapshot.json" --port 4100
}

if [ -n "$previous" ]; then
    say "Install and set up an earlier version"
    install "$previous"
    set_up
    echo '{}' >"$state/.secrets/azure-login.json"
    chmod 600 "$state/.secrets/azure-login.json"
    before=$(cksum <"$state/.secrets/proxy.key")
    say "Upgrade from it"
    install
    [ "$before" = "$(cksum <"$state/.secrets/proxy.key")" ] || fail "the local key changed"
    if with_systemd; then
        systemctl is-active mintweir mintweir.socket || fail "the upgrade stopped the service"
        wait_until_ready
    fi
fi

say "Install"
install
getent passwd mintweir >/dev/null || fail "no service account"
getent group mintweir-users >/dev/null || fail "no group for users"
if [ -z "$previous" ] && with_systemd && systemctl is-active mintweir; then
    fail "the service runs before setup"
fi

say "Set up without questions"
set_up

if with_systemd; then
    systemctl is-active mintweir
    systemctl is-enabled mintweir
    systemctl is-active mintweir.socket
    systemctl is-enabled mintweir.socket
    [ "$(ps -o user= -p "$(systemctl show -P MainPID mintweir)")" = mintweir ] ||
        fail "the service does not run under its own account"
else
    mintweir start >"$work/log" 2>&1 &
fi
wait_until_ready
# Neither the service nor the command in a container goes on as root.
if pgrep -u root -f "mintweir.(cli|proxy)" >/dev/null; then fail "the proxy runs as root"; fi
mintweir check

say "Access"
useradd -m member
useradd -m stranger
usermod -aG mintweir-users member
runuser -u mintweir-admin -- sh -c "umask 077; echo '{}' >$state/.secrets/azure-login.json"

for file in $(find "$state/.secrets" "$state/.local" -type f); do
    [ "$(stat -c %U "$file")" != root ] || fail "$file belongs to root"
done
for account in mintweir mintweir-admin; do
    getent passwd "$account" | grep -q ':/nonexistent:.*nologin$' ||
        [ -n "$previous" ] || fail "somebody could sign in as $account"
done

as member mintweir check
as member mintweir configure
as member grep -q astra /home/member/.copilot/providers.json
refused as member cat "$state/.secrets/foundry.json"
refused as member cat "$state/.secrets/azure-login.json"
# Managing the shared proxy takes sudo; setup would begin one of the user's own.
refused as member mintweir target
grep -q sudo "$work/refused" || fail "no hint about sudo"
grep -q "'mintweir setup'" "$work/refused" || fail "no hint about a setup of one's own"
[ ! -e /home/member/.local/state/mintweir ] || fail "a refused command wrote something"

# The user's own model list, as the README says to create it.
models=$state/.local/foundry-models.json
cp /usr/lib/mintweir/lib/python3*/site-packages/mintweir/data/foundry-models.json "$models"
sed -i 's/922000/123456/' "$models"
rm /home/member/.copilot/providers.json
as member mintweir configure
as member grep -q 123456 /home/member/.copilot/providers.json || fail "the model list is not used"
chmod 600 "$models"
refused as member mintweir configure
grep -q "sudo chmod 644 $models" "$work/refused" || fail "no hint about the model list"
chmod 644 "$models"

refused as stranger mintweir check
grep -q mintweir-users "$work/refused" || fail "no hint about the group"
refused as stranger cat "$state/.secrets/proxy.key"
refused as stranger ls "$state/.secrets"

# This route of LiteLLM would send the Azure key to a server of the caller.
[ "$(post_as_member /cache/settings/test)" = 404 ] || fail "an admin route is served"

as mintweir cat "$state/.secrets/foundry.json" >/dev/null
refused as mintweir cat "$state/.secrets/azure-login.json"
refused as mintweir touch "$state/.secrets/new"
refused as mintweir touch "$state/.local/new"
refused as mintweir touch /usr/lib/mintweir/new
refused as mintweir-admin touch /usr/lib/mintweir/new
refused as mintweir-admin touch /etc/systemd/system/new.service
if with_systemd; then
    refused as member mintweir service stop
    grep -q "run it with sudo" "$work/refused" || fail "no hint about sudo for the service"
    as member mintweir service status | grep -q "shared by this machine"
fi

# Root's rights end where they are not needed.
mintweir stats
mintweir report
[ "$(stat -c %U "$state/.local/telemetry/report.html")" = mintweir ] ||
    fail "root wrote where the proxy may"
mintweir report --output "$work/report.html"
[ "$(stat -c %U "$work/report.html")" = root ] || fail "the caller's file belongs to another"
refused mintweir launch
grep -q "without sudo" "$work/refused" || fail "launch does not say how to run it"

say "The port stays with the proxy"
refused take_port
if with_systemd; then
    systemctl stop mintweir.service
    refused take_port
    # The request of a client starts the service again, and is answered.
    as member mintweir check || wait_until_ready
    systemctl is-active mintweir

    systemctl kill --signal=KILL --kill-whom=all mintweir.service
    refused take_port
    wait_until_ready
fi

if with_systemd; then
    say "A setup of a user's own, without root"
    useradd -m owner
    # Starts the systemd of the user, as signing in does.
    loginctl enable-linger owner
    waited=0
    until [ -S "/run/user/$(id -u owner)/systemd/private" ]; do
        waited=$((waited + 1)); [ "$waited" -lt 30 ] || fail "no systemd for the user"
        sleep 1
    done
    own=/home/owner/.local/state/mintweir
    cp "$work/key" "$work/snapshot.json" /home/owner/
    chown owner: /home/owner/key /home/owner/snapshot.json
    session owner mintweir setup --endpoint https://my-foundry.openai.azure.com \
        --key-file /home/owner/key --snapshot /home/owner/snapshot.json --port 4200
    session owner mintweir service status | tee "$work/status"
    grep -q "your own" "$work/status" || fail "it is not the user's own"
    session owner mintweir check
    session owner mintweir configure
    grep -q 4200 /home/owner/.copilot/providers.json || fail "configured for another proxy"
    [ "$(stat -c %U:%a "$own/.secrets/foundry.json")" = owner:600 ] || fail "others may read the key"
    refused as stranger cat "$own/.secrets/foundry.json"
    refused as stranger ls "$own"
    pid=$(session owner systemctl --user show -P MainPID mintweir)
    [ "$(ps -o user= -p "$pid")" = owner ] || fail "it does not run as the user"

    say "Both proxies at once, and the port of the user's own"
    as member mintweir check
    refused take_port 4200
    session owner systemctl --user kill --signal=KILL --kill-whom=all mintweir.service
    refused take_port 4200
    waited=0
    until session owner mintweir check >/dev/null 2>&1; do
        waited=$((waited + 1)); [ "$waited" -lt 90 ] || fail "the user's proxy did not come back"
        sleep 1
    done
    pid=$(session owner systemctl --user show -P MainPID mintweir)
fi

say "Install again, as an upgrade does"
key=$(cksum <"$state/.secrets/proxy.key")
list=$(cksum <"$models")
install
[ "$list" = "$(cksum <"$models")" ] || fail "the model list changed"
[ "$key" = "$(cksum <"$state/.secrets/proxy.key")" ] || fail "the local key changed"
if with_systemd; then
    systemctl is-active mintweir || fail "the upgrade stopped the service"
    wait_until_ready
    as member mintweir check
    waited=0
    until [ "$(session owner systemctl --user show -P MainPID mintweir)" != "$pid" ] &&
        session owner mintweir check >/dev/null 2>&1; do
        waited=$((waited + 1)); [ "$waited" -lt 90 ] || fail "the user's proxy was not restarted"
        sleep 1
    done
fi

say "Remove"
remove
if with_systemd; then
    refused session owner systemctl --user is-active mintweir.service
    refused session owner systemctl --user is-active mintweir.socket
    [ -e "$own/.secrets/foundry.json" ] || fail "removal deleted the user's settings"
fi
if with_systemd && { systemctl is-active mintweir || systemctl is-active mintweir.socket; }; then
    fail "the service outlived its package"
fi
[ ! -e /usr/bin/mintweir ] || fail "the command was left behind"
[ -e "$state/.secrets/foundry.json" ] || fail "removal deleted the settings"

if command -v apt-get >/dev/null; then
    apt-get purge -qq -y mintweir >/dev/null
    [ ! -e "$state" ] || fail "purge kept the keys"
    [ ! -e /etc/systemd/system/mintweir.socket.d ] || fail "purge kept the port"
fi

say "Everything passed"
