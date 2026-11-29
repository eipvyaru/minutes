#!/usr/bin/env bash
set -euo pipefail

docker build --platform linux/amd64 --target test --tag dz07-ci-test .
docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
    --cpus 1 --memory 768m --tmpfs '/scratch:rw,noexec,nosuid,nodev,size=1280m,mode=1777' dz07-ci-test
docker build --platform linux/amd64 --target app --tag dz07-ci-app .
docker build --platform linux/amd64 --target media --tag dz07-ci-media .

containers=()
cleanup() {
    if (( ${#containers[@]} )); then
        docker container rm -f "${containers[@]}" >/dev/null
    fi
}
trap cleanup EXIT
fixture_token=dz07-ci-fixture-token-never-a-secret
common=(--network none --read-only --cap-drop ALL --security-opt no-new-privileges)

app=$(docker run -d "${common[@]}" --tmpfs '/data:rw,noexec,nosuid,nodev,size=64m,mode=0700,uid=10001,gid=10001' \
    -e MINUTES_DATA_DIR=/data dz07-ci-app)
containers+=("$app")
media=$(docker run -d "${common[@]}" --tmpfs '/data:rw,noexec,nosuid,nodev,size=64m,mode=0700,uid=10001,gid=10001' \
    -e MEDIA_DATA_DIR=/data -e MEDIA_SERVICE_TOKEN="$fixture_token" dz07-ci-media)
containers+=("$media")
worker=$(docker run -d "${common[@]}" --tmpfs '/data:rw,noexec,nosuid,nodev,size=64m,mode=0700,uid=10001,gid=10001' \
    -e MINUTES_DATA_DIR=/data -e ASR_SERVICE_URL=http://asr:8796 -e ASR_SERVICE_TOKEN="$fixture_token" \
    -e MEDIA_SERVICE_URL=http://media-service:8798 -e MEDIA_SERVICE_TOKEN="$fixture_token" \
    dz07-ci-app python -m minutes.worker)
containers+=("$worker")

wait_for() {
    local container=$1
    shift
    for ((attempt=0; attempt<20; attempt++)); do
        if docker exec "$container" "$@" >/dev/null 2>&1; then
            return 0
        fi
        sleep 1
    done
    docker logs --tail 20 "$container" >&2
    return 1
}
http_ok='import sys; from urllib.request import urlopen; assert all(urlopen(url, timeout=2).status == 200 for url in sys.argv[1:])'
wait_for "$app" python -c "$http_ok" http://127.0.0.1:8797/readyz http://127.0.0.1:8797/
wait_for "$media" python -c "$http_ok" http://127.0.0.1:8798/ready
wait_for "$worker" python -c 'import sqlite3,time; db=sqlite3.connect("file:/data/minutes.db?mode=ro", uri=True); row=db.execute("SELECT updated_at FROM worker_heartbeat WHERE singleton=1").fetchone(); assert row and 0 <= time.time()-row[0] <= 15'
echo "Container readiness passed"
