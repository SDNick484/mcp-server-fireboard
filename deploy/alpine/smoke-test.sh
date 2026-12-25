#!/bin/sh
# CI: install and run both services in a stock alpine:3.24 container (the deploy host's release, with its
# own python3), against the simulator.
# Proves the dependencies install on musl, the install layout and permissions, that OpenRC starts and
# stops both services, that `track` waits without a token and goes on after `login` as the service user,
# that an MCP call over HTTP works, that Access settings turn the Access check on, and that installing
# again upgrades the code and keeps the settings, the token, and the history.
#   docker run --rm -v "$PWD:/src:ro" alpine:3.24 sh /src/deploy/alpine/smoke-test.sh
# Nothing here reaches FireBoard: FIREBOARD_API_URL is a loopback address before any service starts.
set -eu

# On failure, say where as a GitHub annotation, with the end of the service logs.
report() {
	status=$?
	if [ "$status" != 0 ]; then
		tail_log=$(tail -n 20 "${STEP_LOG:-/var/log/mcp-server-fireboard/server.log}" /var/log/mcp-server-fireboard/track.log 2>/dev/null |
			sed ':a;N;$!ba;s/%/%25/g;s/\n/%0A/g')
		echo "::error title=Alpine smoke test failed (exit $status)::last step: ${STEP:-?}%0A$tail_log"
		printf '\nFAILED at step: %s\n' "${STEP:-?}" >&2
		cat /var/log/mcp-server-fireboard/*.log >&2 2>/dev/null || true
	fi
}
trap report EXIT
step() { STEP=$1; printf '\n==== %s\n' "$STEP"; }
ok() { printf 'ok: %s\n' "$*"; }

USER_NAME=mcp-fireboard
SERVE=mcp-server-fireboard
TRACK=mcp-server-fireboard-track
PREFIX=/opt/mcp-server-fireboard
ETC=/etc/mcp-server-fireboard
STATE=/var/lib/mcp-server-fireboard
LOGS=/var/log/mcp-server-fireboard
BIN=$PREFIX/venv/bin/mcp-server-fireboard
HEALTH=http://127.0.0.1:8722/healthz
URL=http://127.0.0.1:8722/fireboard/mcp
SIM=http://127.0.0.1:8723
as_service() { su -s /bin/sh $USER_NAME -c "$*"; }
wait_health() {
	for _ in $(seq 100); do curl -fsS "$HEALTH" >/dev/null 2>&1 && return 0; sleep 0.2; done
	return 1
}
# The process running `-m fireboard_mcp $1`, from /proc: busybox ps cuts long command lines short.
pid_of() {
	for d in /proc/[0-9]*; do
		if tr '\0' ' ' <"$d/cmdline" 2>/dev/null | grep -q -- "^[^ ]*python[^ ]* -m fireboard_mcp $1 "; then
			echo "${d#/proc/}"
			return 0
		fi
	done
}

# A copy, because pip builds beside the sources and /src is read-only. It keeps .git, for the commit stamp.
apk add --no-cache openrc curl git >/dev/null
cp -R /src /tmp/src

step 'clean install'
sh /tmp/src/deploy/alpine/install.sh /tmp/src
echo "FIREBOARD_API_URL=$SIM" >>$ETC/env # before anything runs: nothing may reach FireBoard

step 'file modes'
[ "$(stat -c '%a %U:%G' $ETC)" = "750 root:$USER_NAME" ]
[ "$(stat -c '%a %U:%G' $ETC/env)" = "640 root:$USER_NAME" ]
[ "$(stat -c '%a %U:%G' $STATE)" = "700 $USER_NAME:$USER_NAME" ]
[ "$(stat -c '%a %U' $LOGS)" = "750 $USER_NAME" ]
su -s /bin/sh nobody -c "cat $ETC/env" 2>/dev/null && { echo "nobody can read the env file"; false; }
su -s /bin/sh nobody -c "ls $STATE" 2>/dev/null && { echo "nobody can read the state directory"; false; }
for script in /etc/init.d/$SERVE /etc/init.d/$TRACK $PREFIX/run.sh; do sh -n "$script"; done
$PREFIX/run.sh --version
if $PREFIX/run.sh doctor >/tmp/root.log 2>&1; then echo "run.sh ran a command as root"; false; fi
ok "settings and state are closed to other users, and the scripts parse"

step 'service start, with no token'
# OpenRC in a container: it needs to believe it has booted, and that the network (which the
# services `need`) is provided by the host
printf 'rc_sys="docker"\nrc_provide="loopback net"\n' >>/etc/rc.conf
mkdir -p /run/openrc && touch /run/openrc/softlevel
rc-service $SERVE start
rc-service $TRACK start
wait_health
curl -fsS $HEALTH
echo
sleep 8 # longer than a respawn delay, so a tracker that exits would show
rc-service $SERVE status
rc-service $TRACK status
track_pid=$(pid_of track)
[ -n "$track_pid" ] && [ "$(stat -c %U "/proc/$track_pid")" = $USER_NAME ]
serve_pid=$(pid_of 'serve --http')
[ -n "$serve_pid" ] && [ "$(stat -c %U "/proc/$serve_pid")" = $USER_NAME ]
grep -q 'track: started' $LOGS/track.log
cat $LOGS/track.log
[ ! -e $STATE/token ]
ok "both services run as $USER_NAME, and track stays up without a token"

step 'running commit'
commit=$(git -c safe.directory=/tmp/src -C /tmp/src rev-parse HEAD)
[ "$(sed -n 1p $PREFIX/COMMIT)" = "$commit" ]
[ "$(stat -c '%a %U' $PREFIX/COMMIT)" = "644 root" ]
curl -fsS $URL/healthz | grep -q "\"commit\": \"$commit\""
curl -fsS $HEALTH | grep -q '"repo": "SDNick484/mcp-server-fireboard"'
ok "/healthz reports $commit"

step 'login as the service user, against the simulator'
su -s /bin/sh $USER_NAME -c "$BIN simulate --port 8723 --at start" >/tmp/sim.log 2>&1 &
for _ in $(seq 100); do grep -q FIREBOARD_TOKEN /tmp/sim.log && break; sleep 0.1; done
# login needs a terminal: give it one, and type the answers.
cat >/tmp/login.py <<'PY'
import os, pty, sys

pid, terminal = pty.fork()
if pid == 0:
    os.execv("/bin/su", ["su", "-s", "/bin/sh", "mcp-fireboard", "-c", "/opt/mcp-server-fireboard/run.sh login"])
seen = b""
for prompt, answer in ((b"email: ", b"user@example.com\n"), (b"never stored): ", b"not-a-real-password\n")):
    while prompt not in seen:
        seen += os.read(terminal, 1024)
    os.write(terminal, answer)
try:
    while chunk := os.read(terminal, 1024):
        seen += chunk
except OSError:
    pass
print(seen.decode())
sys.exit(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]))
PY
timeout 60 $PREFIX/venv/bin/python /tmp/login.py
[ "$(stat -c '%a %U' $STATE/token)" = "600 $USER_NAME" ]
for _ in $(seq 90); do grep -q 'working again\|the token changed' $LOGS/track.log && break; sleep 1; done
cat $LOGS/track.log
grep -q 'working again\|the token changed' $LOGS/track.log
[ "$(pid_of track)" = "$track_pid" ] # the same process: no restart was needed
[ "$(stat -c '%a %U' $STATE/state.db)" = "600 $USER_NAME" ]
if grep -q "$(cat $STATE/token)" $LOGS/*.log; then echo "the token is in a log"; false; fi
ok "login stored the token, and track went on by itself"
rc-service $SERVE restart # serve reads the token when it starts
wait_health

step 'mcp over http'
H='-H Content-Type:application/json -H Accept:application/json,text/event-stream'
# shellcheck disable=SC2086
SID=$(curl -fsS -D - -o /dev/null $H "$URL" -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"smoke","version":"0"}}}' |
	tr -d '\r' | awk -F': ' 'tolower($1)=="mcp-session-id" {print $2}')
[ -n "$SID" ]
# shellcheck disable=SC2086
curl -fsS $H -H "mcp-session-id: $SID" "$URL" -d '{"jsonrpc":"2.0","method":"notifications/initialized"}' >/dev/null
# shellcheck disable=SC2086
out=$(curl -fsS $H -H "mcp-session-id: $SID" "$URL" -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"fireboard_get_status","arguments":{}}}')
echo "$out" | tail -c 600
echo
echo "$out" | grep -q '"devices":\[{'
ok "fireboard_get_status over HTTP reports the simulated devices"

step 'access from the env file'
# With CF_ACCESS_* in the env file, a request without an Access assertion is refused (nothing here can
# sign one: tests/test_authorization.py covers valid ones), and the health check still answers.
cp -p $ETC/env /tmp/env.before-access
cat >>$ETC/env <<'ENV'
MCP_PUBLIC_HOSTS=mcp.example.com
CF_ACCESS_TEAM_DOMAIN=example.cloudflareaccess.com
CF_ACCESS_AUD=smoke-test-aud
ENV
rc-service $SERVE restart
wait_health
# shellcheck disable=SC2086
code=$(curl -sS -o /dev/null -w '%{http_code}' $H "$URL" -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}')
[ "$code" = 403 ]
cp -p /tmp/env.before-access $ETC/env
rc-service $SERVE restart
wait_health
ok "without an assertion the answer is 403, and /healthz still answers"

step 'track stops in time'
start=$(date +%s)
rc-service $TRACK stop
took=$(($(date +%s) - start))
[ "$took" -le 6 ] || { echo "track took $took s to stop"; false; }
[ -z "$(pid_of track)" ]
grep -q 'track: stopping' $LOGS/track.log
ok "SIGTERM stopped track in $took s"

step 'upgrade with both services stopped: settings, token, and history stay byte for byte'
rc-service $SERVE stop
echo '#FIREBOARD_CALL_BUDGET=13  # smoke: an edited setting' >>$ETC/env
echo 'FIREBOARD_CALL_BUDGET=13' >>$ETC/env
echo 'fake-token-for-the-upgrade-test' >$STATE/token
$PREFIX/venv/bin/python - <<'PY'
import sqlite3

db = sqlite3.connect("/var/lib/mcp-server-fireboard/state.db")
db.execute("INSERT INTO readings (device_key, channel, at, value_f, source) VALUES ('deadbeef', 1, 4000000000, 225.5, 'cloud')")
db.commit()
PY
snapshot() {
	sha256sum $ETC/env $STATE/token $STATE/state.db
	stat -c '%a %U:%G %n' $ETC/env $STATE $STATE/token $STATE/state.db
}
snapshot | tee /tmp/before
# A change to the code, with the same version number, must reach the installed package.
echo 'UPGRADE_MARKER = True' >>/tmp/src/src/fireboard_mcp/__init__.py
chmod 0644 $ETC/env # a mode someone loosened: put back, contents untouched
sh /tmp/src/deploy/alpine/install.sh /tmp/src
snapshot | tee /tmp/after
diff /tmp/before /tmp/after
$PREFIX/venv/bin/python -c 'import fireboard_mcp; assert fireboard_mcp.UPGRADE_MARKER'
for service in $SERVE $TRACK; do
	if rc-service $service status >/dev/null 2>&1; then echo "$service was stopped and is now running"; false; fi
done
ok "the code was replaced, nothing of the operator's changed, and nothing was started"

step 'upgrade with one service running: only that one starts again'
rc-service $SERVE start
wait_health
old_pid=$(pid_of 'serve --http')
sh /tmp/src/deploy/alpine/install.sh /tmp/src
wait_health
rc-service $SERVE status
[ "$(pid_of 'serve --http')" != "$old_pid" ]
[ -z "$(pid_of track)" ]
ok "serve was restarted on the new code, and track stayed stopped"

step 'upgrade with both running'
rc-service $TRACK start
sleep 2
old_serve=$(pid_of 'serve --http')
old_track=$(pid_of track)
sh /tmp/src/deploy/alpine/install.sh /tmp/src
wait_health
sleep 2
[ -n "$(pid_of track)" ] && [ "$(pid_of track)" != "$old_track" ]
[ "$(pid_of 'serve --http')" != "$old_serve" ]
grep -q '^FIREBOARD_CALL_BUDGET=13$' $ETC/env
[ "$(cat $STATE/token)" = fake-token-for-the-upgrade-test ]
$PREFIX/venv/bin/python -c 'import sqlite3
db = sqlite3.connect("/var/lib/mcp-server-fireboard/state.db")
assert db.execute("SELECT value_f FROM readings WHERE device_key = ?", ("deadbeef",)).fetchone() == (225.5,)'
ok "both were restarted, and the setting, the token, and the row are still there"

step 'a failed upgrade leaves the services running'
if sh /tmp/src/deploy/alpine/install.sh /nonexistent >/tmp/failed.log 2>&1; then echo "install of nothing succeeded"; false; fi
wait_health
rc-service $SERVE status
rc-service $TRACK status
ok "pip failed, and both services are running again"

step 'stop'
rc-service $TRACK stop
rc-service $SERVE stop

step 'pytest on musl'
cp -R /src /tmp/tests-src
$PREFIX/venv/bin/pip install --quiet "/tmp/tests-src[dev]"
cd /tmp/tests-src
STEP_LOG=/tmp/pytest.log
$PREFIX/venv/bin/pytest -q -p no:cacheprovider -rfs >"$STEP_LOG" 2>&1 || { cat "$STEP_LOG"; false; }
tail -n 8 "$STEP_LOG"
cd /
STEP_LOG=''
echo
echo "Alpine smoke test passed"
