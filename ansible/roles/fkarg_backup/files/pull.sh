#!/usr/bin/env bash
set -euo pipefail
umask 077
export LC_ALL=C

state_dir="$HOME/.local/state/fkarg-backup"
repo="$state_dir/borg"
borg="${1:-$state_dir/borg-tool/bin/borg}"
remote=pars@fkarg.de
ssh_args=(ssh -F /dev/null -p 44422 -o BatchMode=yes -o StrictHostKeyChecking=yes
          -o ConnectTimeout=10 -o ServerAliveInterval=20 -o ServerAliveCountMax=2
          -o IdentitiesOnly=yes -i "$state_dir/pull-ed25519")
printf -v ssh_command '%q ' "${ssh_args[@]}"

exec 9>"$state_dir/pull.lock"
flock -n 9 || exit 0

work=$(mktemp -d "$state_dir/incoming.XXXXXX")
trap 'rm -rf "$work"' EXIT
rsync --timeout=120 --rsh="$ssh_command" "$remote:LATEST" "$work/"
IFS= read -r generation < "$work/LATEST"
[[ "$generation" =~ ^[0-9]{8}T[0-9]{6}Z$ ]]
captured_at="${generation:0:4}-${generation:4:2}-${generation:6:2}T${generation:9:2}:${generation:11:2}:${generation:13:2}Z"
case "$OSTYPE" in
    darwin*) captured_epoch=$(gdate --date="$captured_at" +%s) ;;
    *) captured_epoch=$(date --date="$captured_at" +%s) ;;
esac
age_seconds=$(( $(date +%s) - captured_epoch ))

if [[ -f "$state_dir/last-success" ]] && [[ "$(<"$state_dir/last-success")" == "$generation" ]]; then
    if (( age_seconds > 172800 )); then
        printf 'The last verified fkarg.de backup is older than 48 hours (%s).\n' "$generation" >&2
        exit 1
    fi
    exit 0
fi

if [[ ! -e "$repo/config" ]]; then
    "$borg" init --encryption=none "$repo"
fi
if ! "$borg" info "$repo::$generation" >/dev/null 2>&1; then
    mkdir "$work/data"
    rsync --recursive --times --timeout=120 --rsh="$ssh_command" "$remote:$generation/" "$work/data/"
    (
        cd "$work/data"
        find . -type f ! -path './SHA256SUMS' -print0 | sort -z | xargs -0 sha256sum --binary
    ) > "$work/actual-sums"
    cmp -s "$work/actual-sums" "$work/data/SHA256SUMS" || {
        printf 'Backup checksums failed for %s.\n' "$generation" >&2
        exit 1
    }
    (
        cd "$work/data"
        "$borg" create --compression zstd,3 --timestamp "$captured_at" "$repo::$generation" .
    )
fi

"$borg" prune --keep-daily=14 "$repo"
"$borg" compact "$repo"
printf '%s\n' "$generation" > "$work/last-success"
mv "$work/last-success" "$state_dir/last-success"
printf 'Verified and archived fkarg.de backup %s.\n' "$generation"
if (( age_seconds > 172800 )); then
    printf 'The VPS export is older than 48 hours.\n' >&2
    exit 1
fi
