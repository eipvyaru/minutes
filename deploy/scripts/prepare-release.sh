#!/usr/bin/env bash
set -euo pipefail

sha=${1:?Supply the exact 40-character release SHA}
[[ $# == 1 && $sha =~ ^[0-9a-f]{40}$ ]]
[[ $(uname -s) == Linux && $(uname -m) == x86_64 ]]
root=$(git rev-parse --show-toplevel)
cd "$root"
[[ $(git rev-parse HEAD) == "$sha" ]]

for dir in .runtime .runtime/tmp .runtime/artifacts; do
    [[ ! -L $dir ]]
    mkdir -p -- "$dir"
done
work=$(mktemp -d "$root/.runtime/tmp/release.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
mkdir "$work/payload" "$work/tmp" "$work/build-source"
export TMPDIR="$work/tmp" PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
export SOURCE_DATE_EPOCH
SOURCE_DATE_EPOCH=$(git show -s --format=%ct "$sha")

entries=(requirements.lock pyproject.toml src templates deploy)
for optional in static migrations; do
    if git cat-file -e "$sha:$optional" 2>/dev/null; then
        entries+=("$optional")
    fi
done
git ls-tree -r "$sha" -- "${entries[@]}" | awk '$1 != "100644" && $1 != "100755" { exit 1 }'
git archive "$sha" -- "${entries[@]}" | tar -x -C "$work/payload"

payload="$work/payload"
mkdir "$payload/wheelhouse"
printf '%s\n' "$sha" >"$payload/RELEASE_SHA"
cp -R -- "$payload/src" "$payload/pyproject.toml" "$work/build-source/"
python3.12 -m venv "$work/build"
builder="$work/build/bin/python"
"$builder" -m pip install --require-hashes --only-binary=:all: -r "$payload/deploy/scripts/build-requirements.lock"
"$builder" -m pip download --require-hashes --only-binary=:all: -r "$payload/requirements.lock" -d "$payload/wheelhouse"
"$builder" -m pip wheel --no-deps --no-index --no-build-isolation -w "$payload/wheelhouse" "$work/build-source"

python3.12 -m venv "$work/install"
runtime="$work/install/bin/python"
"$runtime" -m pip install --no-index --find-links "$payload/wheelhouse" --require-hashes --only-binary=:all: -r "$payload/requirements.lock"
"$runtime" -m pip install --no-index --no-deps "$payload"/wheelhouse/minutes_ai-*.whl
"$runtime" -m pip check
PYTHONDONTWRITEBYTECODE=1 "$runtime" -I -c 'import minutes.main, minutes.worker, media_service.main'

(
    cd "$payload"
    find . -type f ! -name SHA256SUMS -print0 | LC_ALL=C sort -z | xargs -0 sha256sum >SHA256SUMS
)
archive="$work/minutes-$sha.tar.gz"
tar -C "$payload" --sort=name --mtime="@$SOURCE_DATE_EPOCH" --owner=0 --group=0 --numeric-owner -cf - . | gzip -n >"$archive"
python3.12 "$payload/deploy/scripts/verify-release.py" "$archive" "$sha"
destination="$root/.runtime/artifacts/minutes-$sha.tar.gz"
if [[ -e $destination || -L $destination ]]; then
    [[ -f $destination && ! -L $destination ]]
    cmp -- "$archive" "$destination"
else
    mv -T -- "$archive" "$destination"
fi
(
    cd "$(dirname "$destination")"
    sha256sum "$(basename "$destination")"
) >"$work/digest"
digest="$destination.sha256"
if [[ -e $digest || -L $digest ]]; then
    [[ -f $digest && ! -L $digest ]]
    cmp -- "$work/digest" "$digest"
else
    mv -T -- "$work/digest" "$digest"
fi
printf 'Release archive %s\n' "$destination"
