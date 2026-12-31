#!/bin/sh
# Install the packages on this machine, use them, and remove them again.
#
# Run as root on a disposable system, such as a container. Give it the
# directory with the packages. It uses a made-up key and never contacts Azure.
set -eu

packages=$1
state=/var/lib/mintweir
work=$(mktemp -d)
chmod 755 "$work"

say() { printf '\n== %s\n' "$*"; }
fail() { echo "FAILED: $*" >&2; exit 1; }
as() { user=$1; shift; runuser -u "$user" -- "$@"; }
refused() { if "$@" >"$work/refused" 2>&1; then fail "was allowed: $*"; fi; }
with_systemd() { [ -d /run/systemd/system ]; }

# Try to listen on the proxy's port, as a program that wants to receive the
# clients' keys would.
take_port() {
    as stranger /usr/lib/mintweir/bin/python3 -I -c '
import socket
with socket.socket() as thief:
    thief.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    thief.bind(("127.0.0.1", 4100))
    thief.listen()'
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
    install() { apt-get install -qq -y --reinstall "$packages"/*_"$architecture".deb >/dev/null; }
    remove() { apt-get remove -qq -y mintweir >/dev/null; }
    apt-get update -qq
elif command -v zypper >/dev/null; then
    architecture=$(uname -m)
    install() {
        zypper --quiet --non-interactive install --force --allow-unsigned-rpm \
            "$packages"/*."$architecture".rpm >/dev/null
    }
    remove() { zypper --quiet --non-interactive remove mintweir >/dev/null; }
else
    architecture=$(uname -m)
    install() {
        action=install
        ! rpm -q mintweir >/dev/null || action=reinstall
        dnf -q -y "$action" "$packages"/*."$architecture".rpm >/dev/null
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

say "Install"
install
getent passwd mintweir >/dev/null || fail "no service account"
getent group mintweir-users >/dev/null || fail "no group for users"
if with_systemd && systemctl is-active mintweir; then
    fail "the service runs before setup"
fi

say "Set up without questions"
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
set_up

if with_systemd; then
    systemctl is-active mintweir
    systemctl is-enabled mintweir
    systemctl is-active mintweir.socket
    systemctl is-enabled mintweir.socket
    [ "$(ps -o user= -p "$(systemctl show -P MainPID mintweir)")" = mintweir ] ||
        fail "the service does not run under its own account"
else
    # With the account and groups of the unit. Without -g, the first group after
    # -G would replace the account's own, which may read the model key.
    runuser -u mintweir -g mintweir -G mintweir-users -- \
        env HOME=/tmp mintweir start >"$work/log" 2>&1 &
fi
wait_until_ready
mintweir check

say "Access"
useradd -m member
useradd -m stranger
usermod -aG mintweir-users member
echo '{}' >"$state/.secrets/azure-login.json"
chmod 600 "$state/.secrets/azure-login.json"

as member mintweir check
as member mintweir configure
as member grep -q astra /home/member/.copilot/providers.json
refused as member cat "$state/.secrets/foundry.json"
refused as member cat "$state/.secrets/azure-login.json"
refused as member mintweir setup --endpoint x
grep -q sudo "$work/refused" || fail "no hint about sudo"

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
fi

say "Remove"
remove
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
