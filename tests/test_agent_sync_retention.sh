#!/usr/bin/env bash
set -euo pipefail

sync_script="$(cd "$(dirname "$0")/.." && pwd)/scripts/agent-sync"
test_root="$(mktemp -d)"
trap 'rm -rf "$test_root"' EXIT

home_dir="$test_root/home"
hub_dir="$test_root/hub with spaces"
fake_bin="$test_root/bin"
mkdir -p "$fake_bin"

day_ago() {
	date "-v-${1}d" +%F 2>/dev/null || date -d "$1 days ago" +%F
}

expired="$(day_ago 8)"
boundary="$(day_ago 7)"
today="$(day_ago 0)"

for machine in "$home_dir" "$hub_dir"; do
	root="$machine/.agent-sync-conflicts"
	mkdir -p "$root/$expired/project" "$root/$boundary/project" "$root/$today/project" \
		"$root/manual" "$machine/.claude/projects/project"
	printf '%s\n' older >"$root/$expired/project/session.jsonl"
	touch -t 200001010000 "$root/$today/project/current" "$machine/.claude/projects/project/live.jsonl"
	ln -s "$root/manual" "$root/2000-01-01"
done

cat >"$fake_bin/ssh" <<'EOF'
#!/usr/bin/env bash
case "${*: -1}" in
	true|'ls -1 .claude/projects 2>/dev/null'|'mkdir -p .gemini/antigravity-cli') ;;
	'bash -s') bash -s ;;
	*) echo "Unexpected SSH call" >&2; exit 1 ;;
esac
EOF

cat >"$fake_bin/rsync" <<'EOF'
#!/usr/bin/env bash
for arg in "$@"; do
	[ "$arg" != '--files-from=-' ] || cat >/dev/null
done
EOF
chmod +x "$fake_bin/ssh" "$fake_bin/rsync"

run_sync() {
	HOME="$home_dir" AGENT_SYNC_CANON_HOME="$hub_dir" PATH="$fake_bin:$PATH" \
		"$sync_script" "$@"
}

AGENT_SYNC_DRY=1 run_sync both
run_sync file "$home_dir/.claude/projects/project/live.jsonl"
for machine in "$home_dir" "$hub_dir"; do
	test -f "$machine/.agent-sync-conflicts/$expired/project/session.jsonl"
done

run_sync both
for machine in "$home_dir" "$hub_dir"; do
	root="$machine/.agent-sync-conflicts"
	if [ -e "$root/$expired" ]; then
		echo "The normal sync did not prune the eight-day-old conflict bucket" >&2
		exit 1
	fi
	test -d "$root/$boundary"
	test -f "$root/$today/project/current"
	test -d "$root/manual"
	test -L "$root/2000-01-01"
	test -f "$machine/.claude/projects/project/live.jsonl"
done

printf 'agent-sync conflict retention test passed\n'
