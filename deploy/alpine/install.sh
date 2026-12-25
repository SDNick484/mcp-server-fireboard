#!/bin/sh
# Install mcp-server-fireboard as two OpenRC services on Alpine (e.g. a Proxmox LXC).
#
#   sh deploy/alpine/install.sh [SOURCE]      # SOURCE: a checkout dir or a pip spec
#
# Layout (each part owned so the services can read their settings, keep the token to themselves,
# and change nothing else):
#   /opt/mcp-server-fireboard/venv     the code                    root:root            0755
#   /opt/mcp-server-fireboard/run.sh   the service command         root:root            0755
#   /opt/mcp-server-fireboard/COMMIT   the installed commit, if any root:root            0644
#   /etc/mcp-server-fireboard/env      HTTP, Access, MQTT settings root:mcp-fireboard   0640
#   /var/lib/mcp-server-fireboard/     config.json, the token,     mcp-fireboard        0700 / files 0600
#                                      and state.db (FIREBOARD_CONFIG_DIR)
#   /var/log/mcp-server-fireboard/     server.log, track.log       mcp-fireboard        0750
#   /etc/init.d/mcp-server-fireboard          the OpenRC script (MCP over HTTP)
#   /etc/init.d/mcp-server-fireboard-track    the poller (history, and MQTT)
#
# Running it again upgrades the code and keeps the settings, the token, and the history. Both services
# are stopped while the code is replaced, and only those that were running are started again.
# It never asks for or prints a token: `login`, run as the service user, stores one.
# COMMIT (the SHA installed, and this repo) is what /healthz and /fireboard/mcp/healthz report; the
# default SOURCE is pinned to main's current commit first, so the stamp names what pip installed.
set -eu

SRC="${1:-git+https://github.com/SDNick484/mcp-server-fireboard}"
USER_NAME=mcp-fireboard
SERVICES="mcp-server-fireboard mcp-server-fireboard-track"
PREFIX=/opt/mcp-server-fireboard
ETC=/etc/mcp-server-fireboard
STATE=/var/lib/mcp-server-fireboard
HERE=$(cd "$(dirname "$0")" && pwd)

[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }

# python3 and its venv module; every compiled dependency (cryptography, pydantic-core) ships a
# musl wheel, so no compiler is needed.
apk add --no-cache python3 py3-pip openrc git >/dev/null

if ! id "$USER_NAME" >/dev/null 2>&1; then
	addgroup -S "$USER_NAME"
	adduser -S -D -H -h "$STATE" -s /sbin/nologin -G "$USER_NAME" "$USER_NAME"
fi

# Which commit SOURCE is, worked out before pip (commit.sh, shared with the sibling servers)
. "$HERE/commit.sh"
REPO=SDNick484/mcp-server-fireboard
pinned=$(commit_source "$SRC" "$REPO")
SRC=$(printf '%s\n' "$pinned" | sed -n 1p)
COMMIT=$(printf '%s\n' "$pinned" | sed -n 2p)

# Stop what is running before its code is replaced. The trap starts the same services again however
# this script ends, so a failed upgrade does not leave them down.
RUNNING=
for service in $SERVICES; do
	if [ -e "/etc/init.d/$service" ] && rc-service "$service" status >/dev/null 2>&1; then
		RUNNING="$RUNNING $service"
	fi
done
start_again() {
	status=$?
	trap - EXIT
	for service in $RUNNING; do
		rc-service "$service" start || {
			echo "install.sh: $service was running and did not start again" >&2
			status=1
		}
	done
	exit "$status"
}
trap start_again EXIT
trap 'exit 1' HUP INT TERM
for service in $RUNNING; do
	rc-service "$service" stop
done

python3 -m venv "$PREFIX/venv"
"$PREFIX/venv/bin/pip" install --quiet --upgrade pip
"$PREFIX/venv/bin/pip" install --quiet --upgrade "$SRC"
# Only now that pip succeeded (set -e stops before this otherwise), so COMMIT never names code that isn't installed
write_commit "$PREFIX" "$COMMIT" "$REPO"
install -m 0755 "$HERE/run.sh" "$PREFIX/run.sh"

install -d -m 0750 -o root -g "$USER_NAME" "$ETC"
[ -e "$ETC/env" ] || install -m 0640 -o root -g "$USER_NAME" "$HERE/env.example" "$ETC/env"
# An existing file keeps its contents. Its owner and mode are put back, so no other user can read it.
chown root:"$USER_NAME" "$ETC/env"
chmod 0640 "$ETC/env"
install -d -m 0700 -o "$USER_NAME" -g "$USER_NAME" "$STATE"
install -d -m 0750 -o "$USER_NAME" -g "$USER_NAME" /var/log/mcp-server-fireboard
for service in $SERVICES; do
	install -m 0755 "$HERE/$service.initd" "/etc/init.d/$service"
done

AS_SERVICE="su -s /bin/sh $USER_NAME -c"
echo "Installed $("$PREFIX/venv/bin/mcp-server-fireboard" --version)."
echo "Next, as the service user: log in (it asks for your FireBoard email and password, and stores only"
echo "the token it gets back), check, then start both services:"
echo "  $AS_SERVICE '$PREFIX/run.sh login'"
echo "  $AS_SERVICE '$PREFIX/run.sh check'"
echo "  rc-update add mcp-server-fireboard default && rc-service mcp-server-fireboard start"
echo "  rc-update add mcp-server-fireboard-track default && rc-service mcp-server-fireboard-track start"
echo "The poller may also be started first: without a token it waits, and goes on within a minute of login."
echo "The MCP service reads the token when it starts: restart it after a login made while it was running."
echo "It listens on 127.0.0.1:8722/fireboard/mcp. For a Claude connector, set CF_ACCESS_* and"
echo "MCP_PUBLIC_HOSTS in $ETC/env (README, 'Run it as services on Alpine')."
