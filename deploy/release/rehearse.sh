#!/bin/sh
# CI: rehearse ha-deploy's release mode against this repo, with the real deployer, in a
# throwaway Alpine container of the deploy host's release.
#
#   docker run --rm -v "$PWD":/src:ro alpine:3.24 sh /src/deploy/release/rehearse.sh
#
# It installs ha-deploy (pinned below), installs this server the plain way (install.sh) with a
# marker in its settings and in its data, and then:
#   1. adopts it into release mode at the commit under test (A): the build runs unprivileged, both
#      services restart from /opt/.../current, and /healthz reports A; both markers survive
#   2. deploys a second commit (B) and sees /healthz report B, and both services running B
#   3. deploys a commit that cannot start (C) and sees the deployer put B back by itself
#   4. removes what install.sh left behind and checks run.sh and both services still work
# Prints "ALL OK" last. It tests the commit that is checked out (HEAD), not uncommitted changes.
# What it cannot show: OpenRC as PID 1, the real network, and the real settings.
#
# Two services. ha-deploy restarts every service in the manifest on every deploy, so both must be
# running something after a restart. Both do with nothing configured: the MCP server answers
# /healthz, and `track` waits for a token. No token is given, and FIREBOARD_API_URL is a loopback
# address where nothing listens, so nothing here can reach FireBoard.
set -eu

# The ha-deploy commit this was written against (0.7.1). Bump it with the contract.
HA_DEPLOY_REPO=https://github.com/SDNick484/ha-deploy
HA_DEPLOY_SHA=f1eb24d5bb45ec14db7877d0df87af5730daeb43

ID=mcp-fireboard
SERVICE=mcp-server-fireboard
TRACK=mcp-server-fireboard-track
SVC_USER=mcp-fireboard
PKG=fireboard_mcp
DEST=/opt/$SERVICE
ETC=/etc/$SERVICE
DATA=/var/lib/$SERVICE
HEALTH=http://127.0.0.1:8722/healthz
CHECKOUT=/srv/mcp/$SERVICE
ORIGIN=/srv/origin/$SERVICE.git
WORK=/srv/origin/work
STATE=/var/lib/ha-deploy-status/$ID.json

step() { printf '\n==== %s\n' "$*"; }
dump() {
	for f in $(ls -t /var/log/ha-deploy/$ID/*.log 2>/dev/null | head -n 2); do
		printf '\n---- %s\n' "$f"; tail -n 60 "$f"
	done
	[ -f /var/log/$SERVICE/server.log ] && { printf '\n---- service log\n'; tail -n 30 /var/log/$SERVICE/server.log; }
	[ -f /var/log/$SERVICE/track.log ] && { printf '\n---- tracker log\n'; tail -n 30 /var/log/$SERVICE/track.log; }
	[ -f "$STATE" ] && { printf '\n---- %s\n' "$STATE"; cat "$STATE"; }
	return 0
}
fail() {
	printf '\nFAIL: %s\n' "$*" >&2
	echo "::error title=Release rehearsal failed::$*"
	dump
	exit 1
}
ok() { printf 'ok: %s\n' "$*"; }
as_deploy() { su -s /bin/sh deploy -c "cd / && $*"; }
git_deploy() { as_deploy "git -c user.name=Rehearsal -c user.email=rehearsal@example.com $*"; }
as_service() { su -s /bin/sh $SVC_USER -c "$*"; }
health_commit() {
	curl -s -m 5 "$HEALTH" 2>/dev/null |
		python3 -c 'import json, sys; print(json.load(sys.stdin).get("commit", ""))' 2>/dev/null || true
}
wait_commit() {
	for _ in $(seq 100); do [ "$(health_commit)" = "$1" ] && return 0; sleep 0.2; done
	return 1
}
state() { python3 -c 'import json, sys; print(eval(sys.argv[2], {"s": json.load(open(sys.argv[1]))}))' "$STATE" "$1"; }
# The interpreter a running server was started with (its argv[0]), from /proc: busybox ps cuts
# long command lines short. $1 is what follows `-m $PKG` on its command line: `serve --http` for
# the MCP server, `track` for the tracker.
server_exe() {
	for d in /proc/[0-9]*; do
		if tr '\0' ' ' <"$d/cmdline" 2>/dev/null | grep -q -- "-m $PKG $1 "; then
			tr '\0' '\n' <"$d/cmdline" | sed -n 1p
			return 0
		fi
	done
	return 0
}
# Both services are running from the code under $1 (a directory prefix such as $DEST/venv or
# $DEST/releases/<sha>/venv). The tracker is given a few seconds: its first start is a restart
# like any other, but a respawn after a failed start has a delay.
both_run_from() {
	for _ in $(seq 50); do
		case $(server_exe 'track') in $1/*) break ;; esac
		sleep 0.2
	done
	case $(server_exe 'serve --http') in $1/*) ;; *) fail "the MCP server runs '$(server_exe 'serve --http')', expected $1" ;; esac
	case $(server_exe 'track') in $1/*) ;; *) fail "the tracker runs '$(server_exe 'track')', expected $1" ;; esac
}

step "What the host already has: OpenRC, git, curl"
apk add --no-cache openrc git curl python3 >/dev/null
# OpenRC in a container: it needs to believe it has booted, and that the network (which the
# services `need`) is provided by the host
printf 'rc_sys="docker"\nrc_provide="loopback net"\n' >>/etc/rc.conf
mkdir -p /run/openrc /etc/logrotate.d && touch /run/openrc/softlevel

step "ha-deploy at ${HA_DEPLOY_SHA%"${HA_DEPLOY_SHA#???????}"}"
git clone -q "$HA_DEPLOY_REPO" /tmp/ha-deploy
git -C /tmp/ha-deploy -c advice.detachedHead=false checkout -q "$HA_DEPLOY_SHA"
sh /tmp/ha-deploy/install.sh >/tmp/ha-deploy-install.log 2>&1 || { cat /tmp/ha-deploy-install.log; fail "ha-deploy's install.sh failed"; }

step "The repo: A is the commit under test, B is a good change, C cannot start"
A=$(git -c safe.directory=/src -C /src rev-parse HEAD)
install -d -o deploy -g deploy /srv/origin
git -c safe.directory='*' clone -q --bare file:///src "$ORIGIN"
chown -R deploy:deploy "$ORIGIN"
git_deploy "clone -q $ORIGIN $WORK"
git_deploy "-C $WORK checkout -q -B main $A"
as_deploy "echo '# rehearsal: release B' >>$WORK/src/$PKG/__init__.py"
git_deploy "-C $WORK commit -q -am B"
B=$(as_deploy "git -C $WORK rev-parse HEAD")
as_deploy "echo 'raise SystemExit(\"rehearsal: release C cannot start\")' >$WORK/src/$PKG/__main__.py"
git_deploy "-C $WORK commit -q -am C"
C=$(as_deploy "git -C $WORK rev-parse HEAD")
git_deploy "-C $WORK push -q -f $ORIGIN $A:refs/heads/main"
git_deploy "clone -q -b main $ORIGIN $CHECKOUT"
echo "A=$A B=$B C=$C"

step "0. the plain install (install.sh), both services running, with a marker in the settings and in the data"
cp -R /src /tmp/app   # pip builds beside the sources, and /src is read-only
sh /tmp/app/deploy/alpine/install.sh /tmp/app >/dev/null
echo '# rehearsal marker' >>$ETC/env
echo 'FIREBOARD_API_URL=http://127.0.0.1:9' >>$ETC/env
as_service "echo marker >$DATA/marker"
rc-service $SERVICE start >/dev/null
rc-service $TRACK start >/dev/null
wait_commit "$A" || fail "the plain install does not report A on $HEALTH"
both_run_from "$DEST/venv"
ok "install.sh's services are running from $DEST/venv"

step "1. adopt at A, over the running plain install"
cat >/etc/ha-deploy/projects.conf <<REG
$ID name="MCP FireBoard" mode=release repo=SDNick484/$SERVICE src=$CHECKOUT dest=$DEST service=$SERVICE,$TRACK user=$SVC_USER health=$HEALTH
REG
/opt/ha-deploy/bin/ha-deploy-root sync-doas
as_deploy "ha-deploy manifest-check $CHECKOUT/deploy/app.toml --project $ID" || fail "deploy/app.toml is outside the registry pins"
as_deploy "ha-deploy adopt $ID --sha $A" || fail "adopt failed"
wait_commit "$A" || fail "health reports '$(health_commit)' after adopt, expected A"
[ "$(readlink -f $DEST/current)" = "$DEST/releases/$A" ] || fail "current points at $(readlink -f $DEST/current)"
both_run_from "$DEST/releases/$A/venv"
[ "$(state 's["result"]')" = adopted ] || fail "state file result is $(state 's["result"]')"
grep -q '^# rehearsal marker$' $ETC/env || fail "adopt lost the marker in $ETC/env"
[ "$(cat $DATA/marker)" = marker ] || fail "adopt lost the marker in $DATA"
[ "$(cat $DEST/current/COMMIT | sed -n 1p)" = "$A" ] || fail "COMMIT in the release is not A"
ok "adopted: both services run releases/A, health reports A, and both markers survive"

step "2. deploy B"
git_deploy "-C $WORK push -q $ORIGIN $B:refs/heads/main"
as_deploy "ha-deploy run $ID deploy" >/dev/null || fail "deploy of B failed"
wait_commit "$B" || fail "health reports '$(health_commit)', expected B"
both_run_from "$DEST/releases/$B/venv"
[ "$(state '(s["result"], s["running"], s["previous"])')" = "('deployed', '$B', '$A')" ] || fail "state file after B: $(state 's')"
loose=$(find $DEST/releases $DEST/current ! -type l \( ! -user root -o -perm -0020 -o -perm -0002 \) | head -n 5)
[ -z "$loose" ] || fail "not root-owned, or writable by others, in a release: $loose"
ok "deployed B: health reports B, and both services run releases/B"

step "3. deploy C, which cannot start: the deployer must put B back"
git_deploy "-C $WORK push -q $ORIGIN $C:refs/heads/main"
if as_deploy "ha-deploy run $ID deploy" >/dev/null; then fail "deploy of C reported success"; fi
wait_commit "$B" || fail "health reports '$(health_commit)' after the rollback, expected B"
both_run_from "$DEST/releases/$B/venv"
[ "$(state 's["result"]')" = rolled_back ] || fail "state file result is $(state 's["result"]')"
[ "$(state '"'"$C"'" in s["bad"]')" = True ] || fail "C is not on the state file's bad list"
[ "$(cat $DATA/marker)" = marker ] || fail "the rollback lost the marker in $DATA"
grep -q '^# rehearsal marker$' $ETC/env || fail "the rollback lost the marker in $ETC/env"
ok "C was rolled back: health reports B, both services run releases/B, C is marked bad, and both markers survive"

step "4. without what install.sh left in $DEST: run.sh and a restart of both services"
rm -rf $DEST/venv $DEST/run.sh $DEST/COMMIT
as_service "$DEST/current/run.sh --version" || fail "run.sh does not run from the release"
rc-service $SERVICE restart >/dev/null
rc-service $TRACK restart >/dev/null
wait_commit "$B" || fail "after a restart health reports '$(health_commit)', expected B"
both_run_from "$DEST/releases/$B/venv"
ok "run.sh and both services need only $DEST/current"

rc-service $TRACK stop >/dev/null
rc-service $SERVICE stop >/dev/null
printf '\nALL OK\n'
