#!/usr/bin/env bash
set -euo pipefail

[[ $# == 0 && $(uname -s) == Linux && $(uname -m) == x86_64 ]]
python3.12 --version
df -h /var/www /var/lib
df -Pi /var/www /var/lib
printf 'CPU count: %s\n' "$(getconf _NPROCESSORS_ONLN)"
awk '/MemTotal|MemAvailable|SwapTotal/ { print }' /proc/meminfo

if ! curl --noproxy '*' -fsS --max-time 4 -o /dev/null http://127.0.0.1:8796/ready; then
    echo 'Shared ASR readiness failed' >&2
    exit 1
fi
echo 'Shared ASR ready'

listeners=$(ss -Hln 'sport = :8797 or sport = :8798')
printf 'Minutes and Media listener inventory:\n%s\n' "$listeners"
if command -v ffmpeg >/dev/null && command -v ffprobe >/dev/null; then
    ffmpeg -version | sed -n '1p'
    ffprobe -version | sed -n '1p'
else
    echo 'FFmpeg/FFprobe: installation or compatible existing Media must be authorized separately'
fi
if curl --noproxy '*' -fsS --max-time 4 -o /dev/null http://127.0.0.1:8798/ready 2>/dev/null; then
    echo 'Media responds on 8798; version and ownership review required before reuse'
else
    echo 'Media readiness on 8798 not confirmed'
fi
for entry in /var/www/minutes/current /var/www/media-service/current; do
    if [[ -L $entry ]]; then
        printf '%s -> %s\n' "$entry" "$(readlink -- "$entry")"
    fi
done
