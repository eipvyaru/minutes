#!/usr/bin/env bash
# Root-owned SSH forced command; runs as the unprivileged project deploy user.
set -euo pipefail
umask 077
command_text=${SSH_ORIGINAL_COMMAND:-}
pattern='^minutes-deploy ([0-9a-f]{40}) (none|[0-9a-f]{40}) ([0-9a-f]{64})$'
[[ $command_text =~ $pattern ]] || { echo 'Rejected deploy command' >&2; exit 1; }
sha=${BASH_REMATCH[1]}
previous=${BASH_REMATCH[2]}
digest=${BASH_REMATCH[3]}
staging=/var/www/minutes/staging
[[ -d $staging && ! -L $staging ]]
approval=$staging/tools/approved-release
[[ -f $approval && ! -L $approval && $(stat -c %u "$approval") == 0 ]]
[[ $(cat "$approval") == "$sha $digest $previous" ]]
target=$staging/minutes-$sha.tar.gz
temporary=$(mktemp "$staging/incoming.XXXXXXXX")
trap 'rm -f -- "$temporary"' EXIT
head -c 268435457 >"$temporary"
[[ $(stat -c%s -- "$temporary") -le 268435456 ]]
[[ $(sha256sum "$temporary" | cut -d' ' -f1) == "$digest" ]]
if [[ -e $target || -L $target ]]; then
    [[ -f $target && ! -L $target ]]
    cmp -- "$temporary" "$target"
else
    mv -T -- "$temporary" "$target"
fi
[[ ! -L $target.sha256 ]]
checksum=$(mktemp "$staging/digest.XXXXXXXX")
trap 'rm -f -- "$temporary" "$checksum"' EXIT
printf '%s  %s\n' "$digest" "minutes-$sha.tar.gz" >"$checksum"
mv -T -- "$checksum" "$target.sha256"
sudo -n /var/www/minutes/staging/tools/remote-deploy.sh "$sha" "$previous"
