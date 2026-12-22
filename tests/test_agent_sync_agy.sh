#!/usr/bin/env bash
set -euo pipefail

# agy conversations sync by UUID. Settled conversations travel both ways;
# scratch/ and SQLite sidecars never do, and a conversation a running agy may be
# writing to is left alone in both directions.
sync_script="$(cd "$(dirname "$0")/.." && pwd)/scripts/agent-sync"
test_root="$(mktemp -d)"
trap 'rm -rf "$test_root"' EXIT

home_dir="$test_root/home"
hub_dir="$test_root/hub"
fake_bin="$test_root/bin"
mkdir -p "$home_dir" "$hub_dir" "$fake_bin"

# Real rsync, with the "remote" side run locally from the hub's home directory.
cat >"$fake_bin/ssh" <<EOF
#!/usr/bin/env bash
while [ \$# -gt 0 ]; do
	case "\$1" in
	-o) shift 2 ;;
	-*) shift ;;
	*) break ;;
	esac
done
shift
cd "$hub_dir" && exec bash -c "\$*"
EOF
chmod +x "$fake_bin/ssh"

old() { touch -t 202601010000 "$@"; }
local_agy="$home_dir/.gemini/antigravity-cli"
hub_agy="$hub_dir/.gemini/antigravity-cli"

# Settled local conversation.
mkdir -p "$local_agy/conversations" "$local_agy/annotations" \
	"$local_agy/brain/aaa/.system_generated/logs" "$local_agy/brain/aaa/scratch"
printf 'db\n' >"$local_agy/conversations/aaa.db"
printf 'title:"A"\n' >"$local_agy/annotations/aaa.pbtxt"
printf '{}\n' >"$local_agy/brain/aaa/.system_generated/logs/transcript.jsonl"
printf 'big\n' >"$local_agy/brain/aaa/scratch/blob"
# Live local conversation: open WAL.
mkdir -p "$local_agy/brain/bbb"
printf 'db\n' >"$local_agy/conversations/bbb.db"
printf 'wal\n' >"$local_agy/conversations/bbb.db-wal"
printf 'live\n' >"$local_agy/brain/bbb/notes.md"
# Local-only state that must stay local.
printf 'x\n' >"$local_agy/history.jsonl"
find "$local_agy" -exec touch -t 202601010000 {} +

# Hub: one conversation from another host, plus a newer copy of the live one.
mkdir -p "$hub_agy/conversations" "$hub_agy/brain/ccc"
printf 'db\n' >"$hub_agy/conversations/ccc.db"
printf 'db-wal-stale\n' >"$hub_agy/conversations/ccc.db-wal"
printf 'remote\n' >"$hub_agy/brain/ccc/notes.md"
printf 'hub-newer\n' >"$hub_agy/conversations/bbb.db"

HOME="$home_dir" AGENT_SYNC_CANON_HOME="$hub_dir" PATH="$fake_bin:$PATH" \
	"$sync_script" both

fail() { echo "FAIL: $*" >&2; exit 1; }

[ -f "$hub_agy/conversations/aaa.db" ] || fail "settled .db not pushed"
[ -f "$hub_agy/annotations/aaa.pbtxt" ] || fail "annotation not pushed"
[ -f "$hub_agy/brain/aaa/.system_generated/logs/transcript.jsonl" ] || fail "transcript not pushed"
[ ! -e "$hub_agy/brain/aaa/scratch" ] || fail "scratch pushed"
[ ! -e "$hub_agy/conversations/bbb.db-wal" ] || fail "WAL pushed"
[ ! -e "$hub_agy/brain/bbb" ] || fail "live conversation pushed"
[ ! -e "$hub_agy/history.jsonl" ] || fail "host-local state pushed"

[ -f "$local_agy/conversations/ccc.db" ] || fail "remote .db not pulled"
[ -f "$local_agy/brain/ccc/notes.md" ] || fail "remote brain not pulled"
[ ! -e "$local_agy/conversations/ccc.db-wal" ] || fail "remote WAL pulled"
[ "$(cat "$local_agy/conversations/bbb.db")" = db ] || fail "live .db overwritten by pull"
[ -f "$local_agy/brain/aaa/scratch/blob" ] || fail "local scratch removed"

# Harness selection: a codex-only run leaves agy alone; `agent-sync agy` syncs it.
mkdir -p "$local_agy/brain/ddd"
printf 'db\n' >"$local_agy/conversations/ddd.db"
find "$local_agy/conversations/ddd.db" "$local_agy/brain/ddd" -exec touch -t 202601010000 {} +
run() { HOME="$home_dir" AGENT_SYNC_CANON_HOME="$hub_dir" PATH="$fake_bin:$PATH" "$sync_script" "$@"; }
run push codex 2>/dev/null
[ ! -e "$hub_agy/conversations/ddd.db" ] || fail "codex-only run synced agy"
run agy 2>/dev/null
[ -f "$hub_agy/conversations/ddd.db" ] || fail "agy-only run did not push"
grep -q '^both agy: ' "$home_dir/.agent-sync.state" || fail "run not recorded in state file"
out="$(run state agy)"
grep -Eq 'agy +[1-9][0-9]* live conversation' <<<"$out" || fail "state does not report the live conversation"
out="$(run stats agy)"
grep -Eq '^agy +4 +.* 4 ' <<<"$out" || fail "stats miscounted local agy conversations"

printf 'agent-sync agy test passed\n'
