#!/bin/sh
# What the OpenRC services run (as user mcp-fireboard). Loads the environment file, then replaces
# itself with the server, so supervise-daemon watches the server process itself. With no arguments
# it is `serve --http` (the MCP service); mcp-server-fireboard-track passes `track` (the poller).
# Run it by hand, as the service user, for the other commands:
#   su -s /bin/sh mcp-fireboard -c '/opt/mcp-server-fireboard/run.sh login'
#   su -s /bin/sh mcp-fireboard -c '/opt/mcp-server-fireboard/run.sh doctor'
set -eu
# As root, a command would leave a token or a state.db that the services cannot read.
if [ "$(id -u)" = 0 ] && [ "${1:-}" != --version ]; then
	echo "run.sh: run this as the service user: su -s /bin/sh mcp-fireboard -c '$0 $*'" >&2
	exit 1
fi
ENV_FILE="${MCP_FIREBOARD_ENV:-/etc/mcp-server-fireboard/env}"
if [ -r "$ENV_FILE" ]; then
	set -a  # export every variable the file sets
	# shellcheck disable=SC1090
	. "$ENV_FILE"
	set +a
fi
export FIREBOARD_CONFIG_DIR="${FIREBOARD_CONFIG_DIR:-/var/lib/mcp-server-fireboard}"
# The venv beside this script: /opt/mcp-server-fireboard/venv after install.sh, or the release's own
# under ha-deploy's release mode, where this is /opt/mcp-server-fireboard/current/run.sh (a link
# to the running release, hence readlink). `python -m`, not the venv's mcp-server-fireboard script:
# that script names the interpreter by the path the venv was built at, and a release is built in
# one place and run from another.
here=$(dirname "$(readlink -f "$0")")
BIN="$here/venv/bin/python"
if [ "$#" -gt 0 ]; then
	exec "$BIN" -m fireboard_mcp "$@"
fi
# MCP_SERVE_ARGS is split into words on purpose (e.g. "--dry-run")
# shellcheck disable=SC2086
exec "$BIN" -m fireboard_mcp serve --http ${MCP_SERVE_ARGS:-}
