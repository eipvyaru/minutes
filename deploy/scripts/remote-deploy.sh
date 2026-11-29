#!/usr/bin/env bash
# Install this root-owned helper once under the approved deployment bootstrap.
set -euo pipefail

[[ $# == 2 && $1 =~ ^[0-9a-f]{40}$ && ( $2 == none || $2 =~ ^[0-9a-f]{40}$ ) ]]
sha=$1
expected_previous=$2
root=/var/www/minutes
media_root=/var/www/media-service
staging=$root/staging
archive=$staging/minutes-$sha.tar.gz
release=$root/releases/$sha
media_release=$media_root/releases/$sha
[[ -f $archive && ! -L $archive && -f $archive.sha256 && ! -L $archive.sha256 ]]
[[ -d $staging && ! -L $staging && -d $staging/tools && ! -L $staging/tools ]]
[[ ! -L $staging/tools/deploy.lock ]]
exec 9>"$staging/tools/deploy.lock"
flock -n 9
work=$(mktemp -d "$staging/release.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
mkdir -m 0700 -- "$work/tmp" "$work/cache"
export TMPDIR="$work/tmp" XDG_CACHE_HOME="$work/cache" PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
cd "$staging"
checksum_line=$(cat -- "$archive.sha256")
expected_digest=${checksum_line%% *}
[[ $expected_digest =~ ^[0-9a-f]{64}$ ]]
[[ $checksum_line == "$expected_digest  minutes-$sha.tar.gz" ]]
approval=$staging/tools/approved-release
[[ -f $approval && ! -L $approval && $(stat -c %u "$approval") == 0 ]]
[[ $(cat "$approval") == "$sha $expected_digest $expected_previous" ]]
python3.12 - "$archive" "$work/archive.tar.gz" <<'PY'
import os, shutil, stat, sys
source = os.open(sys.argv[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
try:
    info = os.fstat(source)
    if not stat.S_ISREG(info.st_mode) or info.st_size > 268435456:
        raise SystemExit('Invalid release archive')
    target = os.open(sys.argv[2], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(source, 'rb', closefd=False) as src, os.fdopen(target, 'wb') as dst:
        copied = 0
        while chunk := src.read(min(1024 * 1024, 268435457 - copied)):
            copied += len(chunk)
            if copied > 268435456:
                raise SystemExit('Release archive is too large')
            dst.write(chunk)
finally:
    os.close(source)
PY
private_archive=$work/archive.tar.gz
[[ $(sha256sum "$private_archive" | cut -d' ' -f1) == "$expected_digest" ]]
python3.12 "$staging/tools/verify-release.py" "$private_archive" "$sha"

previous=none
if [[ -L $root/current ]]; then
    previous=$(basename "$(readlink -f -- "$root/current")")
    [[ $previous =~ ^[0-9a-f]{40}$ ]]
    [[ $(readlink -f -- "$root/current") == "$root/releases/$previous" ]]
fi
[[ $previous == "$expected_previous" ]] || { echo 'Release drift detected' >&2; exit 1; }
created_media=false
if [[ ! -L $media_root/current ]]; then
    if ss -Hln 'sport = :8798' | grep -q .; then
        echo 'Port 8798 is occupied by an unknown service' >&2
        exit 1
    fi
    created_media=true
else
    existing_media=$(readlink -f -- "$media_root/current")
    [[ $existing_media == "$media_root/releases/"* && -d $existing_media ]]
fi
[[ -f /etc/minutes/app.env && -f /etc/minutes/htpasswd ]]
if [[ $created_media == true ]]; then [[ -f /etc/media-service/app.env ]]; fi
for directory in "$root" /var/lib/minutes /var/backups/minutes; do
    [[ ! -L $directory ]]
done
if [[ $created_media == true ]]; then
    for directory in "$media_root" /var/lib/media-service; do [[ ! -L $directory ]]; done
fi
[[ -f /etc/letsencrypt/live/minutes.ai-run.ru/fullchain.pem ]]
[[ -f /etc/letsencrypt/live/minutes.ai-run.ru/privkey.pem ]]
command -v ffmpeg >/dev/null
command -v ffprobe >/dev/null
curl --noproxy '*' -fsS --max-time 5 -o /dev/null http://127.0.0.1:8796/ready
[[ $(df -Pk "$root" | awk 'NR==2 {print $4}') -gt 1048576 ]]

prior_minutes_enabled=false; prior_worker_enabled=false; prior_media_enabled=false
prior_minutes_active=false; prior_worker_active=false; prior_media_active=false
systemctl is-enabled --quiet minutes.service && prior_minutes_enabled=true || true
systemctl is-enabled --quiet minutes-worker.service && prior_worker_enabled=true || true
systemctl is-active --quiet minutes.service && prior_minutes_active=true || true
systemctl is-active --quiet minutes-worker.service && prior_worker_active=true || true
if [[ $created_media == true ]]; then
    systemctl is-enabled --quiet media-service.service && prior_media_enabled=true || true
    systemctl is-active --quiet media-service.service && prior_media_active=true || true
fi

payload=$work/payload
mkdir -m 0700 -- "$payload"
tar -xzf "$private_archive" -C "$payload" --no-same-owner --no-same-permissions
[[ $(cat "$payload/RELEASE_SHA") == "$sha" ]]
if [[ $created_media != true ]]; then
    curl --noproxy '*' -fsS --max-time 5 -o /dev/null http://127.0.0.1:8798/ready
    python3.12 "$payload/deploy/scripts/verify_media_contract.py" http://127.0.0.1:8798
fi
vhost=/etc/nginx/sites-available/minutes.conf
enabled=/etc/nginx/sites-enabled/minutes.conf
if [[ -e $enabled || -L $enabled ]]; then
    [[ -L $enabled && $(readlink -- "$enabled") == "$vhost" ]]
fi
if [[ $previous == none && ( -e $vhost || -L $vhost ) ]]; then
    echo 'Existing vhost conflicts with first deployment' >&2
    exit 1
fi
if [[ -f $vhost && ! -L $vhost ]]; then
    cp -p -- "$vhost" "$work/vhost.previous"
fi
restore_vhost() {
    if [[ -f $work/vhost.previous ]]; then
        cp -p -- "$work/vhost.previous" "$vhost"
    else
        rm -f -- "$vhost" "$enabled"
    fi
}
vhost_touched=false

install_runtime() {
    local source=$1 target=$2
    if [[ ! -e $target ]]; then
        mkdir -m 0755 -- "$target"
        if ! cp -a -- "$source"/. "$target"/ || \
            ! python3.12 -m venv "$target/.venv" || \
            ! "$target/.venv/bin/python" -m pip install --no-index --find-links "$target/wheelhouse" \
                --require-hashes --only-binary=:all: -r "$target/requirements.lock" || \
            ! "$target/.venv/bin/python" -m pip install --no-index --no-deps "$target"/wheelhouse/minutes_ai-*.whl || \
            ! "$target/.venv/bin/python" -m pip check || \
            ! "$target/.venv/bin/python" -I -c 'import minutes.main, minutes.worker, media_service.main'; then
            rm -rf -- "$target"
            return 1
        fi
        chmod -R go-w -- "$target"
        find "$target" -type d -exec chmod a+rx {} +
        find "$target" -type f -exec chmod a+r {} +
    fi
    [[ -d $target && ! -L $target && $(cat "$target/RELEASE_SHA") == "$sha" ]]
    "$target/.venv/bin/python" -I -c 'import minutes.main, minutes.worker, media_service.main'
}

mkdir -p -- "$root/releases" /var/lib/minutes /var/cache/minutes /var/backups/minutes
chmod 0755 "$root" "$root/releases"
id -u minutes >/dev/null 2>&1 || useradd --system --home /nonexistent --shell /usr/sbin/nologin minutes
chown minutes:minutes /var/lib/minutes /var/cache/minutes /var/backups/minutes
chmod 0700 /var/lib/minutes /var/cache/minutes /var/backups/minutes
if [[ $created_media == true ]]; then
    mkdir -p -- "$media_root/releases" /var/lib/media-service /var/cache/media-service
    chmod 0755 "$media_root" "$media_root/releases"
    id -u media-service >/dev/null 2>&1 || useradd --system --home /nonexistent --shell /usr/sbin/nologin media-service
    chown media-service:media-service /var/lib/media-service /var/cache/media-service
    chmod 0700 /var/lib/media-service /var/cache/media-service
fi
install_runtime "$payload" "$release"
if [[ $created_media == true ]]; then
    install_runtime "$payload" "$media_release"
fi
for unit in minutes.service minutes-worker.service; do
    if [[ -f /etc/systemd/system/$unit && ! -L /etc/systemd/system/$unit ]]; then
        cp -p -- "/etc/systemd/system/$unit" "$work/$unit.previous"
    fi
done
if [[ $created_media == true && -f /etc/systemd/system/media-service.service && ! -L /etc/systemd/system/media-service.service ]]; then
    cp -p -- /etc/systemd/system/media-service.service "$work/media-service.service.previous"
fi
restore_units() {
    for unit in minutes.service minutes-worker.service; do
        if [[ -f $work/$unit.previous ]]; then
            cp -p -- "$work/$unit.previous" "/etc/systemd/system/$unit"
        else
            rm -f -- "/etc/systemd/system/$unit"
        fi
    done
    if [[ $created_media == true ]]; then
        if [[ -f $work/media-service.service.previous ]]; then
            cp -p -- "$work/media-service.service.previous" /etc/systemd/system/media-service.service
        else
            rm -f -- /etc/systemd/system/media-service.service
        fi
    fi
    systemctl daemon-reload
}
restore_before_switch() {
    trap - ERR
    restore_vhost
    restore_units
    if [[ $vhost_touched == true ]]; then
        if nginx -t; then systemctl reload nginx || echo 'Nginx reload after rollback failed' >&2
        else echo 'Restored Nginx configuration did not pass validation' >&2; fi
    fi
    if [[ $previous != none ]]; then
        [[ $prior_minutes_active != true ]] || systemctl start minutes.service || true
        [[ $prior_worker_active != true ]] || systemctl start minutes-worker.service || true
    fi
}
trap restore_before_switch ERR
if [[ $created_media == true ]]; then
    install -m 0644 "$payload/deploy/media-service.service" /etc/systemd/system/media-service.service
fi
install -m 0644 "$payload/deploy/minutes.service" /etc/systemd/system/minutes.service
install -m 0644 "$payload/deploy/minutes-worker.service" /etc/systemd/system/minutes-worker.service
vhost_touched=true
install -m 0644 "$payload/deploy/minutes.conf" "$vhost"
ln -sfn "$vhost" "$enabled"
if ! nginx -t; then
    restore_vhost
    restore_units
    exit 1
fi
systemctl daemon-reload

if [[ $previous != none ]]; then
    systemctl stop minutes.service
    for attempt in $(seq 1 60); do
        active=$(python3.12 - <<'PY'
import sqlite3
db = sqlite3.connect('file:/var/lib/minutes/minutes.db?mode=ro', uri=True)
running = db.execute("SELECT count(*) FROM jobs WHERE state='running'").fetchone()[0]
receiving = db.execute("SELECT count(*) FROM recordings WHERE status='RECEIVING' AND deleted=0").fetchone()[0]
print(running + receiving)
PY
        )
        [[ $active == 0 ]] && break
        sleep 5
    done
    if [[ $active != 0 ]]; then
        echo 'Active jobs did not drain' >&2
        restore_before_switch
        exit 1
    fi
    systemctl stop minutes-worker.service
fi
if [[ -f /var/lib/minutes/minutes.db ]]; then
    python3.12 - <<'PY'
import sqlite3
db = sqlite3.connect('file:/var/lib/minutes/minutes.db?mode=ro', uri=True)
running = db.execute("SELECT count(*) FROM jobs WHERE state='running'").fetchone()[0]
receiving = db.execute("SELECT count(*) FROM recordings WHERE status='RECEIVING' AND deleted=0").fetchone()[0]
db.close()
if running or receiving:
    raise SystemExit('Active jobs or uploads; retry deployment after they finish')
PY
fi
backup=/var/backups/minutes/$(date -u +%Y%m%dT%H%M%SZ)-$previous
mkdir -m 0700 -- "$backup"
if [[ -f /var/lib/minutes/minutes.db ]]; then
    python3.12 - "$backup/minutes.db" <<'PY'
import sqlite3, sys
from pathlib import Path
source = sqlite3.connect('file:/var/lib/minutes/minutes.db?mode=ro', uri=True)
target = sqlite3.connect(sys.argv[1])
source.backup(target)
target.close()
source.close()
PY
fi
if [[ -f /var/lib/minutes/minutes.db ]]; then
    python3.12 - "$backup" <<'PY'
import re, shutil, sqlite3, sys
from pathlib import Path
root = Path('/var/lib/minutes')
backup = Path(sys.argv[1])
db = sqlite3.connect('file:/var/lib/minutes/minutes.db?mode=ro', uri=True)
for identifier, document in db.execute('SELECT id,document FROM recordings WHERE deleted=0'):
    if not re.fullmatch(r'[0-9a-f]{32}', identifier):
        raise SystemExit('Invalid recording ID in database')
    if document:
        if not re.fullmatch(r'minutes-[0-9]+\.docx', document):
            raise SystemExit('Invalid document name in database')
        source = root / identifier / document
        if (root / identifier).is_symlink():
            raise SystemExit('Symlink in recording data')
        if source.is_file() and not source.is_symlink():
            target = backup / identifier
            target.mkdir(mode=0o700)
            shutil.copy2(source, target / document)
db.close()
PY
fi
"$release/.venv/bin/python" "$release/deploy/scripts/backup_tools.py" prune \
    /var/backups/minutes --keep-days 7

rollback() {
    local exit_status=$?
    trap - ERR EXIT
    if [[ $exit_status == 0 ]]; then
        rm -rf -- "$work"
        return 0
    fi
    set +e
    if [[ $created_media == true ]]; then
        systemctl stop media-service.service || true
        rm -f -- "$media_root/current"
    fi
    restore_vhost
    restore_units
    if [[ $vhost_touched == true ]]; then
        if nginx -t; then systemctl reload nginx || echo 'Nginx reload after rollback failed' >&2
        else echo 'Restored Nginx configuration did not pass validation' >&2; fi
    fi
    if [[ $previous == none ]]; then
        systemctl stop minutes-worker.service minutes.service || true
        rm -f -- "$root/current"
    else
        ln -sfn "$root/releases/$previous" "$root/current.new"
        mv -Tf -- "$root/current.new" "$root/current"
    fi
    unit_states=("minutes.service:$prior_minutes_enabled:$prior_minutes_active"
        "minutes-worker.service:$prior_worker_enabled:$prior_worker_active")
    if [[ $created_media == true ]]; then
        unit_states+=("media-service.service:$prior_media_enabled:$prior_media_active")
    fi
    for unit_state in "${unit_states[@]}"; do
        IFS=: read -r unit was_enabled was_active <<<"$unit_state"
        if [[ $was_enabled == true ]]; then systemctl enable "$unit" || true; else systemctl disable "$unit" || true; fi
        if [[ $was_active == true ]]; then systemctl restart "$unit" || true; else systemctl stop "$unit" || true; fi
    done
    echo "Deployment failed; rollback target: $previous" >&2
    if [[ $previous != none ]]; then
        curl --retry 5 --retry-delay 2 --retry-connrefused --noproxy '*' -fsS --max-time 5 \
            -o /dev/null http://127.0.0.1:8797/readyz || echo 'Rollback health failed' >&2
    fi
    rm -rf -- "$work"
    exit "$exit_status"
}
trap rollback ERR EXIT
if [[ $created_media == true ]]; then
    ln -s "$media_release" "$media_root/current"
    systemctl enable --now media-service.service
fi
curl --retry 12 --retry-delay 1 --retry-connrefused --noproxy '*' -fsS --max-time 5 \
    -o /dev/null http://127.0.0.1:8798/ready
ln -sfn "$release" "$root/current.new"
mv -Tf -- "$root/current.new" "$root/current"
systemctl enable minutes.service minutes-worker.service
systemctl restart minutes.service
worker_heartbeat_before=$(python3.12 - <<'PY'
import sqlite3
try:
    db = sqlite3.connect('file:/var/lib/minutes/minutes.db?mode=ro', uri=True, timeout=2)
    try:
        row = db.execute("SELECT updated_at FROM worker_heartbeat WHERE singleton=1").fetchone()
        print(row[0] if row else 0)
    finally:
        db.close()
except sqlite3.OperationalError:
    print(0)
PY
)
systemctl restart minutes-worker.service
curl --retry 12 --retry-delay 2 --retry-connrefused --noproxy '*' -fsS --max-time 5 \
    -o /dev/null http://127.0.0.1:8797/readyz
worker_ready=false
for attempt in $(seq 1 30); do
    if systemctl is-active --quiet minutes-worker.service \
        && MINUTES_HEARTBEAT_BEFORE="$worker_heartbeat_before" python3.12 - <<'PY'
import sqlite3
import time
db = sqlite3.connect('file:/var/lib/minutes/minutes.db?mode=ro', uri=True, timeout=2)
heartbeat = db.execute("SELECT updated_at FROM worker_heartbeat WHERE singleton=1").fetchone()
assert heartbeat and float(__import__('os').environ['MINUTES_HEARTBEAT_BEFORE']) < heartbeat[0]
assert 0 <= time.time() - heartbeat[0] <= 15
db.close()
PY
    then worker_ready=true; break; fi
    sleep 2
done
[[ $worker_ready == true ]]
[[ $(readlink -f -- "$root/current") == "$release" ]]
nginx -t
systemctl reload nginx
public_status=$(curl --noproxy '*' --silent --show-error --output /dev/null --write-out '%{http_code}' \
    --max-time 15 https://minutes.ai-run.ru/)
[[ $public_status == 401 ]]
deploy_ready_status=$(curl --noproxy '*' --silent --show-error --output /dev/null --write-out '%{http_code}' \
    --resolve minutes.ai-run.ru:443:127.0.0.1 --max-time 15 https://minutes.ai-run.ru/__deploy_ready)
[[ $deploy_ready_status == 200 ]]
trap - ERR
echo "Deployed $sha; previous $previous; backup $backup"
