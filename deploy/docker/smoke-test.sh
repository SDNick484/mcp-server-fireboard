#!/bin/sh
# Smoke test for the image built from deploy/docker/Dockerfile (CI's docker job):
#   sh deploy/docker/smoke-test.sh <image> <expected version> [name prefix]
# Checks that it runs as a non-root user, prints the expected version, that `serve --http` answers /healthz,
# and that `track` stays up with no token and stops in time, both on one volume. The containers have no
# network, so nothing can reach FireBoard. It removes what it made, by name.
set -eu
image=$1 version=$2 prefix=${3:-fireboard-test-smoke}
serve=$prefix-serve track=$prefix-track once=$prefix-once volume=$prefix-data

cleanup() {
	docker rm -f "$serve" "$track" "$once" >/dev/null 2>&1 || true
	docker volume rm "$volume" >/dev/null 2>&1 || true
}
trap cleanup EXIT
run_once() { docker run --rm --name "$once" --network none -v "$volume:/data" "$@"; }

user=$(docker inspect -f '{{.Config.User}}' "$image")
case $user in "" | 0 | root) echo "image runs as root" >&2; exit 1 ;; esac

got=$(run_once "$image" --version)
case $got in *" $version") ;; *) echo "version: got '$got', want $version" >&2; exit 1 ;; esac

docker volume create "$volume" >/dev/null
docker run -d --name "$serve" --network none -v "$volume:/data" "$image" >/dev/null
docker run -d --name "$track" --network none --no-healthcheck -v "$volume:/data" "$image" track >/dev/null

i=0
until docker exec "$serve" wget -qO- http://127.0.0.1:8722/healthz; do
	i=$((i + 1))
	[ $i -lt 30 ] || { echo "serve did not answer /healthz within 30 s" >&2; docker logs "$serve" >&2; exit 1; }
	sleep 1
done
echo
sleep 5
[ "$(docker inspect -f '{{.State.Running}} {{.RestartCount}}' "$track")" = "true 0" ] || {
	echo "track did not stay up without a token" >&2; docker logs "$track" >&2; exit 1
}
docker logs "$track"
docker logs "$track" 2>&1 | grep -q 'track: started'
# Both use the one volume, and only its owner can read it.
[ "$(docker exec "$serve" stat -c '%a %u' /data)" = "700 10001" ]
[ "$(docker exec "$track" stat -c '%a %u' /data/state.db)" = "600 10001" ]

start=$(date +%s)
docker stop -t 10 "$track" >/dev/null
took=$(($(date +%s) - start))
code=$(docker inspect -f '{{.State.ExitCode}}' "$track")
[ "$code" = 0 ] && [ "$took" -le 7 ] || { echo "track: exit $code after $took s on SIGTERM" >&2; exit 1; }
docker stop -t 15 "$serve" >/dev/null
echo "ok: $got, user $user, /healthz answered, track ran without a token and stopped in $took s"
