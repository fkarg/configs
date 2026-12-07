#!/bin/sh
set -eu

api=http://localhost:8081/v2

check_language() {
    language=$1
    result=$(curl --noproxy '*' -fsS --max-time 30 --data-urlencode "language=$language" \
        --data-urlencode "text=$2" "$api/check")
    printf '%s\n' "$result" | jq -e --arg language "$language" \
        '.language.code == $language and (.matches | length > 0)' >/dev/null
}

check_language de-DE 'Das ist ein Testt.'
check_language en-US 'This is a testt.'

case "$(uname -s)" in
    Darwin) listeners=$(/usr/sbin/lsof -nP -iTCP:8081 -sTCP:LISTEN -Fn | sed -n 's/^n//p') ;;
    Linux) listeners=$(ss -H -ltn 'sport = :8081' | awk '{ print $4 }') ;;
esac

test -n "$listeners"
for listener in $listeners; do
    case "$listener" in
        127.0.0.1:8081|'[::1]:8081') ;;
        *) printf 'Unexpected LanguageTool listener: %s\n' "$listener" >&2; exit 1 ;;
    esac
done

printf '%s\n' 'LanguageTool checks German and English over loopback.'
