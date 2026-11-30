"""Contract tests for the peer-review launcher.

Routing detects the *serving* model rather than relying on the harness name:
under Claudex the Claude Code harness is served by GPT, so a harness-keyed
rule would send GPT to Codex and could mistake a same-family review for one.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


REPO = Path(__file__).resolve().parent.parent
LAUNCHER = REPO / "scripts" / "peer-review"
SHARED_AGENTS = REPO / "coding-agents" / "configs" / "shared" / "AGENTS.md"
ROLE_TASKS = (
    REPO / "ansible" / "roles" / "coding_agents" / "tasks" / "main.yml"
)

ANSWER = (
    '{"verdict":"challenges","findings":[],"counterproposal":"c",'
    '"attempted_falsifications":["tried x"],"unverified":[]}'
)

# Codex writes the bare answer to the file named by -o.
CODEX_STUB = f"""
printf '%s\\n' "$@" >"$RECORD_FILE"
printf 'base=%s\\n' "${{ANTHROPIC_BASE_URL:-unset}}" >>"$RECORD_FILE"
out=""
prev=""
for arg in "$@"; do
    case "$prev" in
        -o|--output-last-message) out="$arg" ;;
    esac
    prev="$arg"
done
printf '%s' '{ANSWER}' >"$out"
"""

# `claude -p --output-format json` emits the whole event stream as an ARRAY,
# and rejects a --json-schema that is a path rather than inline JSON. Both
# behaviours are reproduced here: asserting against a codex-shaped stub is
# what let a broken claude invocation ship.
CLAUDE_STUB = f"""
printf '%s\\n' "$@" >"$RECORD_FILE"
printf 'base=%s\\n' "${{ANTHROPIC_BASE_URL:-unset}}" >>"$RECORD_FILE"
prev=""
for arg in "$@"; do
    case "$prev" in
        --json-schema)
            case "$arg" in
                /*) printf 'Error: --json-schema is not valid JSON\\n' >&2
                    exit 1 ;;
            esac ;;
    esac
    prev="$arg"
done
printf '%s' '[{{"type":"system","subtype":"init"}},'
printf '%s' '{{"type":"result","subtype":"success","is_error":false,'
printf '%s' '"modelUsage":{{"claude-fable-5":{{"costUSD":0.1}}}},'
printf '%s' '"result":"{{}}","structured_output":{ANSWER}}}]'
"""

OPENCODE_CATALOG = json.dumps({"data": [{
    "id": "test-free", "name": "Test Free", "providerID": "opencode",
    "type": "chat", "status": "active", "enabled": True,
    "cost": [{"input": 0, "output": 0, "cache": {"read": 0, "write": 0}}],
}]})

OPENCODE_STUB = f"""
if [ "$1" = api ]; then
    [ "$2 $3" = 'GET /api/model' ] || exit 93
    printf 'api:%s\\n' "$*" >>"$RECORD_FILE"
    printf '%s' '{OPENCODE_CATALOG}'
elif [ "$1" = run ]; then
    printf 'run:%s\\n' "$*" >>"$RECORD_FILE"
    python3 -c 'import json,os; print(json.dumps({{"type":"text","part":{{"type":"text","text":os.environ["OPENCODE_ANSWER"]}}}}))'
else
    exit 94
fi
"""

CATALOG_CODEX_STUB = """
[ "$*" = 'debug models' ] || exit 99
printf 'cli=codex\\n' >>"$RECORD_FILE"
printf '%s' '{"models":[{"slug":"visible-gpt","display_name":"Visible GPT","description":"Visible choice","visibility":"list"},{"slug":"hidden-gpt","display_name":"Hidden GPT","description":"Hidden choice","visibility":"hide"}]}'
"""

CATALOG_CLAUDE_STUB = """
[ "$*" = '-p --input-format stream-json --output-format stream-json --verbose --strict-mcp-config --no-session-persistence' ] || exit 99
printf 'cli=claude base=%s\\n' "${ANTHROPIC_BASE_URL:-unset}" >>"$RECORD_FILE"
python3 -c '
import json, sys
request = json.load(sys.stdin)
assert request["type"] == "control_request"
assert request["request"]["subtype"] == "initialize"
print(json.dumps({"type": "control_response", "response": {
    "subtype": "success", "request_id": request["request_id"], "response": {
        "account": {"email": "PRIVATE-ACCOUNT-MARKER"},
        "models": [{"value": "opus", "resolvedModel": "claude-test-id",
                    "displayName": "Opus", "description": "Claude choice"}]
    }}}))'
"""

FREE_CACHE = {
    "schema": 1,
    "availability": [{"id": "test-free", "name": "Test Free"}],
    "model_ids": ["test-free"],
    "refreshed_at": "2026-01-01T00:00:00+00:00",
    "intelligence_index_version": 5,
    "models": [{"id": "test-free", "display_name": "Test Free",
                "intelligence_index": 10}],
}

RECORD_INPUT = 'printf "material:%s\\n" "$(cat)" >>"$RECORD_FILE"\n'


def write_executable(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\nset -eu\n" + body)
    path.chmod(0o755)


class PeerReviewTests(unittest.TestCase):
    def test_history_round_trip_preserves_full_response_for_both_peers(self) -> None:
        for family in ("claude", "gpt"):
            with self.subTest(family=family), tempfile.TemporaryDirectory() as tmp:
                env = {"XDG_CACHE_HOME": tmp}
                proc, _, _ = self.run_launcher(
                    ["--from", family, "unique history brief"], env,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                records = list((Path(tmp) / "peer-review").glob("*.json"))
                self.assertEqual(len(records), 1)
                review_id = records[0].stem
                self.assertIn(f"--show {review_id}", proc.stderr)
                self.assertEqual(records[0].stat().st_mode & 0o777, 0o600)
                self.assertEqual(records[0].parent.stat().st_mode & 0o777, 0o700)
                recent, calls, _ = self.run_launcher(["--recent"], env, open_stdin=True)
                self.assertEqual(recent.returncode, 0, recent.stderr)
                self.assertEqual(calls, [])
                for expected in (review_id, "unique history brief", "challenges",
                                 json.loads(proc.stdout)["peer_model"], "UTC"):
                    self.assertIn(expected, recent.stdout)
                shown, calls, _ = self.run_launcher(
                    ["--show", review_id], env, open_stdin=True,
                )
                self.assertEqual(shown.returncode, 0, shown.stderr)
                self.assertEqual(calls, [])
                self.assertEqual(shown.stdout, proc.stdout)

    def test_recent_scopes_to_repository_root_and_all_spans_repositories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {"XDG_CACHE_HOME": str(Path(tmp) / "cache")}
            first, second = Path(tmp) / "first", Path(tmp) / "second"
            for repo in (first, second):
                repo.mkdir()
                subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subdir = first / "nested"
            subdir.mkdir()
            for directory, brief in ((subdir, "first review"), (second, "second review")):
                proc, _, _ = self.run_launcher(["--cd", str(directory), brief], env)
                self.assertEqual(proc.returncode, 0, proc.stderr)
            proc, _, _ = self.run_launcher(["--recent", "--cd", str(first)], env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("first review", proc.stdout)
            self.assertNotIn("second review", proc.stdout)
            proc, _, _ = self.run_launcher(["--recent", "--all"], env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("first review", proc.stdout)
            self.assertIn("second review", proc.stdout)
            self.assertLess(proc.stdout.index("second review"), proc.stdout.index("first review"))
            proc, _, _ = self.run_launcher(["--recent", "1", "--all"], env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("second review", proc.stdout)
            self.assertNotIn("first review", proc.stdout)

    def test_recent_defaults_to_five_and_collapses_multiline_briefs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {"XDG_CACHE_HOME": tmp}
            for index in range(6):
                proc, _, _ = self.run_launcher([f"brief-{index}\nsecond line"], env)
                self.assertEqual(proc.returncode, 0, proc.stderr)
            proc, _, _ = self.run_launcher(["--recent"], env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("brief-0", proc.stdout)
            self.assertIn("brief-5 second line", proc.stdout)
            self.assertEqual(proc.stdout.count("Brief:"), 5)

    def test_parallel_reviews_are_all_retrievable_and_material_is_not_saved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {"XDG_CACHE_HOME": tmp}
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda index: self.run_launcher(
                    ["--stdin", f"parallel-{index}"], env,
                    input_text="DO-NOT-CACHE-SUPPORTING-MATERIAL",
                )[0], range(4)))
            records = list((Path(tmp) / "peer-review").iterdir())
            self.assertEqual(len(records), 4)
            self.assertTrue(all(path.suffix == ".json" for path in records))
            recovered = []
            for record in records:
                self.assertNotIn("DO-NOT-CACHE-SUPPORTING-MATERIAL", record.read_text())
                proc, _, _ = self.run_launcher(["--show", record.stem], env)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                recovered.append(proc.stdout)
            self.assertCountEqual(recovered, [proc.stdout for proc in results])

    def test_history_errors_do_not_invoke_peer(self) -> None:
        for args in (["--show", "../outside"], ["--show", "a" * 32],
                     ["--recent", "0"], ["--recent", "3", "extra"],
                     ["--recent", "--models"], ["--all"],
                     ["--recent", "--stdin"], ["--recent", "--show", "a" * 32]):
            with self.subTest(args=args):
                proc, calls, _ = self.run_launcher(args, {}, open_stdin=True)
                self.assertEqual(proc.returncode, 1)
                self.assertEqual(proc.stdout, "")
                self.assertEqual(calls, [])

    def test_empty_history_is_successful_and_does_not_create_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc, calls, _ = self.run_launcher(
                ["--recent"], {"XDG_CACHE_HOME": tmp}, open_stdin=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("No saved reviews", proc.stdout)
            self.assertEqual(calls, [])
            self.assertFalse((Path(tmp) / "peer-review").exists())

    def test_failed_reviews_and_model_discovery_are_not_cached(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {"XDG_CACHE_HOME": tmp}
            proc, _, _ = self.run_launcher(["brief"], env, codex_stub="exit 1\n")
            self.assertEqual(proc.returncode, 1)
            proc, _, _ = self.run_launcher(
                ["--models"], env, codex_stub=CATALOG_CODEX_STUB,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse((Path(tmp) / "peer-review").exists())

    def test_cache_failure_warns_without_losing_answer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blocked = Path(tmp) / "blocked"
            blocked.write_text("not a directory")
            proc, _, _ = self.run_launcher(["brief"], {"XDG_CACHE_HOME": str(blocked)})
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["result"], json.loads(ANSWER))
            self.assertIn("could not save review", proc.stderr)

    def test_recent_shows_finding_and_show_preserves_long_response(self) -> None:
        answer = json.loads(ANSWER)
        answer["findings"] = [{
            "severity": "must", "claim": "Distinctive defect: " + "detail " * 100,
            "evidence": "full evidence " * 100, "next_check": "run the check",
        }]
        with tempfile.TemporaryDirectory() as tmp:
            env = {"XDG_CACHE_HOME": tmp}
            proc, _, _ = self.run_launcher(
                ["brief"], env, codex_stub=CODEX_STUB.replace(ANSWER, json.dumps(answer)),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            recent, _, _ = self.run_launcher(["--recent"], env)
            self.assertEqual(recent.returncode, 0, recent.stderr)
            self.assertIn("challenges: Distinctive defect:", recent.stdout)
            self.assertNotIn("full evidence", recent.stdout)
            review_id = next((Path(tmp) / "peer-review").glob("*.json")).stem
            shown, _, _ = self.run_launcher(["--show", review_id], env)
            self.assertEqual(shown.stdout, proc.stdout)
            self.assertEqual(json.loads(shown.stdout)["result"], answer)

    def test_corrupt_cache_file_does_not_hide_valid_reviews(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {"XDG_CACHE_HOME": tmp}
            proc, _, _ = self.run_launcher(["valid cached review"], env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            broken = Path(tmp) / "peer-review" / "broken.json"
            broken.write_text("{")
            recent, _, _ = self.run_launcher(["--recent"], env)
            self.assertEqual(recent.returncode, 0, recent.stderr)
            self.assertIn("valid cached review", recent.stdout)
            self.assertIn(str(broken), recent.stderr)

    def test_cache_cleanup_failure_still_returns_answer(self) -> None:
        # A filesystem turning read-only can reject both publication and cleanup.
        # Inject failures only at those filesystem boundaries in the child CLI.
        with tempfile.TemporaryDirectory() as tmp:
            fault_dir = Path(tmp) / "faults"
            fault_dir.mkdir()
            (fault_dir / "sitecustomize.py").write_text(
                "from pathlib import Path\n"
                "def read_only(*args, **kwargs):\n"
                "    raise OSError('Synthetic read-only filesystem')\n"
                "Path.replace = read_only\n"
                "Path.unlink = read_only\n"
            )
            proc, _, _ = self.run_launcher(["brief"], {
                "XDG_CACHE_HOME": str(Path(tmp) / "cache"),
                "PYTHONPATH": str(fault_dir),
            })
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["result"], json.loads(ANSWER))
            self.assertIn("could not save review", proc.stderr)

    def test_history_works_without_peer_clis_or_git(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {"XDG_CACHE_HOME": tmp}
            proc, _, _ = self.run_launcher(["brief"], env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            review_id = next((Path(tmp) / "peer-review").glob("*.json")).stem
            utils = Path(tmp) / "utils"
            utils.mkdir()
            for tool in ("rm", "python3"):
                (utils / tool).symlink_to(shutil.which(tool))
            for args in (["--recent"], ["--show", review_id]):
                with self.subTest(args=args):
                    retrieved = subprocess.run(
                        [str(LAUNCHER), *args], capture_output=True, text=True,
                        env={"PATH": str(utils), "HOME": tmp, **env},
                        stdin=subprocess.DEVNULL, timeout=60,
                    )
                    self.assertEqual(retrieved.returncode, 0, retrieved.stderr)
                    if args[0] == "--show":
                        self.assertEqual(retrieved.stdout, proc.stdout)

    def test_launcher_is_directly_executable(self) -> None:
        self.assertTrue(os.access(LAUNCHER, os.X_OK))

    def test_bare_call_ignores_open_inherited_stdin(self) -> None:
        """An open harness pipe used to hang in cat before launching a peer."""
        for family in ("gpt", "claude"):
            with self.subTest(family=family):
                proc, _, _ = self.run_launcher(
                    ["--from", family, "brief"], {}, open_stdin=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_material_requires_explicit_input(self) -> None:
        for family in ("gpt", "claude"):
            for explicit in (False, True):
                with self.subTest(family=family, explicit=explicit):
                    args = ["--from", family, "brief"]
                    if explicit:
                        args.insert(0, "--stdin")
                    proc, lines, _ = self.run_launcher(
                        args, {}, input_text="unique-material-ä\nsecond-line",
                        codex_stub=CODEX_STUB + RECORD_INPUT,
                        claude_stub=CLAUDE_STUB + RECORD_INPUT,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual("unique-material-ä" in "\n".join(lines), explicit)

    def test_file_material_does_not_read_inherited_stdin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "material with spaces.md"
            path.write_text("file-material-ä\nsecond-line")
            for family in ("gpt", "claude"):
                for flag in ("-f", "--file"):
                    with self.subTest(family=family, flag=flag):
                        proc, lines, _ = self.run_launcher(
                            ["--from", family, flag, str(path), "brief"], {},
                            open_stdin=True,
                            codex_stub=CODEX_STUB + RECORD_INPUT,
                            claude_stub=CLAUDE_STUB + RECORD_INPUT,
                        )
                        self.assertEqual(proc.returncode, 0, proc.stderr)
                        self.assertIn(path.read_text(), "\n".join(lines))

    def test_file_and_stdin_material_follow_option_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "material with spaces.md"
            path.write_text("file-material")
            for family in ("gpt", "claude"):
                for stdin_first in (False, True):
                    with self.subTest(family=family, stdin_first=stdin_first):
                        inputs = ["--stdin", "-f", str(path)] if stdin_first else [
                            "-f", str(path), "--stdin",
                        ]
                        proc, lines, _ = self.run_launcher(
                            ["--from", family, *inputs, "brief"], {},
                            input_text="stdin-material",
                            codex_stub=CODEX_STUB + RECORD_INPUT,
                            claude_stub=CLAUDE_STUB + RECORD_INPUT,
                        )
                        self.assertEqual(proc.returncode, 0, proc.stderr)
                        expected = "stdin-material\nfile-material" if stdin_first else (
                            "file-material\nstdin-material"
                        )
                        self.assertIn(expected, "\n".join(lines))

    def test_repeated_files_and_stdin_follow_option_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp) / "first material.md"
            second = Path(tmp) / "second\nmaterial.md"
            first.write_text("first-file")
            second.write_text("second-file")
            for family in ("gpt", "claude"):
                with self.subTest(family=family):
                    proc, lines, _ = self.run_launcher(
                        ["--from", family, "-f", str(first), "--stdin",
                         "--file", str(second), "brief"], {}, input_text="stdin-middle",
                        codex_stub=CODEX_STUB + RECORD_INPUT,
                        claude_stub=CLAUDE_STUB + RECORD_INPUT,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertIn("first-file\nstdin-middle\nsecond-file", "\n".join(lines))

    def test_repeated_files_do_not_read_inherited_stdin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp) / "first.md"
            second = Path(tmp) / "second.md"
            first.write_text("first-file")
            second.write_text("second-file")
            proc, lines, _ = self.run_launcher(
                ["-f", str(first), "-f", str(second), "brief"], {}, open_stdin=True,
                codex_stub=CODEX_STUB + RECORD_INPUT,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("first-file\nsecond-file", "\n".join(lines))

    def test_unreadable_material_file_fails(self) -> None:
        proc, _, _ = self.run_launcher(
            ["-f", "/does-not-exist-peer-material", "brief"], {}, open_stdin=True,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("file", proc.stderr)

    def test_diff_review_requires_explicit_material(self) -> None:
        proc, _, _ = self.run_launcher(
            ["--mode", "diff-review", "brief"], {}, input_text="implicit diff",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("--stdin", proc.stderr)

    def test_lens_reviews_with_the_reviewer_method_not_its_report_format(self) -> None:
        proc, lines, _ = self.run_launcher(
            ["--mode", "diff-review", "--lens", "murphyjitsu-reviewer", "--stdin", "brief"],
            {}, input_text="diff",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        prompt = "\n".join(lines)
        self.assertIn("Review method:", prompt)
        self.assertIn("Imagine the page", prompt)
        self.assertNotIn("## Report", prompt)
        self.assertNotIn("mode: subagent", prompt)
        self.assertNotIn("minimalist pass", prompt)

    def test_lens_is_saved_and_listed_with_the_review(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            env = {"XDG_CACHE_HOME": home}
            proc, _, _ = self.run_launcher(
                ["--mode", "diff-review", "--lens", "security-reviewer", "--stdin", "brief"],
                env, input_text="diff",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            listing, _, _ = self.run_launcher(["--recent", "--all"], env)
            self.assertIn("diff-review[security-reviewer]", listing.stdout)

    def test_lens_requires_diff_review_and_a_known_reviewer(self) -> None:
        proc, _, _ = self.run_launcher(
            ["--mode", "diff-review", "--lens", "reviewer", "--stdin", "brief"],
            {}, input_text="diff",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc, lines, _ = self.run_launcher(["--lens", "security-reviewer", "brief"], {})
        self.assertEqual(proc.returncode, 1)
        self.assertIn("--lens requires --mode diff-review", proc.stderr)
        self.assertEqual(lines, [])
        for lens in ("no-such-reviewer", "../reviewer", "ic"):
            with self.subTest(lens=lens):
                proc, lines, _ = self.run_launcher(
                    ["--mode", "diff-review", "--lens", lens, "--stdin", "brief"],
                    {}, input_text="diff",
                )
                self.assertEqual(proc.returncode, 1)
                self.assertEqual(lines, [])

    def test_target_models_preserve_alias_and_resolved_id_only(self) -> None:
        proc, _, _ = self.run_launcher(
            ["--models", "--peer", "claude"], {"CODEX_THREAD_ID": "test"},
            claude_stub=CATALOG_CLAUDE_STUB, open_stdin=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(set(payload), {"target"})
        self.assertEqual(payload["target"]["cli"], "claude")
        self.assertEqual(payload["target"]["models"], [{
            "id": "opus", "resolved_model": "claude-test-id",
            "display_name": "Opus", "description": "Claude choice",
        }])
        self.assertNotIn("PRIVATE-ACCOUNT-MARKER", proc.stdout + proc.stderr)

    def test_model_listing_can_include_self_and_catalog_visibility(self) -> None:
        proc, _, _ = self.run_launcher(
            ["--models", "--include-self"], {"CODEX_THREAD_ID": "test"},
            claude_stub=CATALOG_CLAUDE_STUB, codex_stub=CATALOG_CODEX_STUB,
            opencode_stub=OPENCODE_STUB, open_stdin=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        own = json.loads(proc.stdout)["self"]
        self.assertEqual(own["cli"], "codex")
        self.assertEqual([(m["id"], m["visibility"]) for m in own["models"]],
                         [("visible-gpt", "list"), ("hidden-gpt", "hide")])

    def test_claudex_model_listing_strips_proxy_only_for_target(self) -> None:
        proc, lines, _ = self.run_launcher(
            ["--models", "--include-self"],
            {"ANTHROPIC_BASE_URL": "http://127.0.0.1:8317"},
            claude_stub=CATALOG_CLAUDE_STUB, open_stdin=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(lines, ["cli=claude base=unset",
                                 "cli=claude base=http://127.0.0.1:8317"])

    def test_codex_model_listing_reports_free_opencode_models_without_review(self) -> None:
        proc, lines, _ = self.run_launcher(
            ["--peer", "opencode", "--models"], {"CODEX_THREAD_ID": "test"},
            opencode_stub=OPENCODE_STUB, open_stdin=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)["target"]
        self.assertEqual(payload["cli"], "opencode")
        self.assertEqual(payload["models"][0]["id"], "opencode/test-free")
        self.assertTrue(payload["models"][0]["available_free"])
        self.assertEqual(lines, ["api:api GET /api/model"])

    def test_terminal_include_self_lists_both_harnesses(self) -> None:
        for options, target, own in (([], "codex", "claude"),
                                     (["--from", "gpt"], "claude", "codex")):
            with self.subTest(options=options):
                proc, _, _ = self.run_launcher(
                    ["--models", "--include-self", *options], {},
                    claude_stub=CATALOG_CLAUDE_STUB,
                    codex_stub=CATALOG_CODEX_STUB, open_stdin=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                payload = json.loads(proc.stdout)
                self.assertEqual(payload["target"]["cli"], target)
                self.assertEqual(payload["self"]["cli"], own)

    def test_listing_rejects_review_input_and_include_self_requires_models(self) -> None:
        for args, error in ((["--models", "--stdin"], "does not accept"),
                            (["--models", "brief"], "does not accept"),
                            (["--include-self", "brief"], "requires --models")):
            with self.subTest(args=args):
                proc, _, _ = self.run_launcher(args, {}, open_stdin=True)
                self.assertEqual(proc.returncode, 1)
                self.assertIn(error, proc.stderr)

    def test_models_is_not_a_review_mode(self) -> None:
        proc, _, _ = self.run_launcher(["--mode", "models"], {}, open_stdin=True)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("unknown mode: models", proc.stderr)

    def test_model_catalog_cli_failure_is_not_success(self) -> None:
        proc, _, _ = self.run_launcher(
            ["--models", "--peer", "claude"], {"CODEX_THREAD_ID": "test"},
            claude_stub="exit 7\n", open_stdin=True,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("claude", proc.stderr)

    def test_model_discovery_error_does_not_echo_initialization_metadata(self) -> None:
        for response in (
            {"subtype": "error", "request_id": "peer-models",
             "error": "PRIVATE-ACCOUNT-MARKER"},
            {"subtype": "success", "request_id": "peer-models",
             "response": {"account": "PRIVATE-ACCOUNT-MARKER"}},
        ):
            with self.subTest(response=response["subtype"]):
                event = json.dumps({"type": "control_response", "response": response})
                proc, _, _ = self.run_launcher(
                    ["--models", "--peer", "claude"], {"CODEX_THREAD_ID": "test"},
                    claude_stub=f"printf '%s\\n' '{event}'\n", open_stdin=True,
                )
                self.assertEqual(proc.returncode, 1)
                self.assertEqual(proc.stdout, "")
                self.assertNotIn("PRIVATE-ACCOUNT-MARKER", proc.stderr)

    def test_help_documents_actions_without_reading_stdin(self) -> None:
        for flag in ("-h", "--help"):
            with self.subTest(flag=flag):
                proc, _, _ = self.run_launcher([flag], {}, open_stdin=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                for option in ("--stdin", "--file", "--include-self", "--models", "--peer",
                               "--recent", "--show", "--all"):
                    self.assertIn(option, proc.stdout)
                self.assertIn("repeatable", proc.stdout)
                self.assertIn("command-line order", proc.stdout)

    def run_launcher(
        self, args: list[str], env_overrides: dict[str, str],
        *, claude_stub: str = CLAUDE_STUB, codex_stub: str = CODEX_STUB,
        opencode_stub: str | None = None, opencode_aa_cache: dict | None = None,
        input_text: str | None = None, open_stdin: bool = False,
        claude_wrapper_on_path: bool = False, multi: bool = False,
    ) -> tuple[subprocess.CompletedProcess[str], list[str], Path]:
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            bin_dir = tmpdir / "bin"
            bin_dir.mkdir()
            record = tmpdir / "record"

            write_executable(bin_dir / "codex", codex_stub)
            write_executable(bin_dir / "claude", claude_stub)
            if opencode_stub is not None:
                write_executable(bin_dir / "opencode", opencode_stub)

            # Prepend the stubs to the real PATH: this host is NixOS, so
            # /usr/bin carries no coreutils and a synthetic PATH loses grep.
            env = {
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "HOME": str(tmpdir),
                "RECORD_FILE": str(record),
                "OPENCODE_ANSWER": ANSWER,
            }
            if opencode_aa_cache is not None:
                cache_path = tmpdir / ".cache" / "peer-review" / "catalog" / "free-models.json"
                cache_path.parent.mkdir(parents=True)
                cache_path.write_text(json.dumps(opencode_aa_cache))
            env.update(env_overrides)
            if claude_wrapper_on_path:
                wrapper_dir = tmpdir / "claude-wrapper"
                wrapper_dir.mkdir()
                (wrapper_dir / "claude").symlink_to(REPO / "scripts" / "claude")
                env["PATH"] = f"{wrapper_dir}:{env['PATH']}"

            child = subprocess.Popen(
                [str(LAUNCHER), *([] if multi else ["--single"]), *args],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                stdin=subprocess.PIPE,
                start_new_session=True,
            )
            try:
                if open_stdin:
                    child.wait(timeout=60)
                stdout, stderr = child.communicate(input_text, timeout=60)
                proc = subprocess.CompletedProcess(args, child.returncode, stdout, stderr)
            finally:
                if child.poll() is None:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.communicate()
            lines = (
                record.read_text().splitlines() if record.exists() else []
            )
            return proc, lines, tmpdir

    def test_plain_claude_session_routes_to_codex(self) -> None:
        proc, lines, _ = self.run_launcher(["brief"], {})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["peer_cli"], "codex")
        self.assertEqual(payload["peer_family"], "gpt")

    def test_claudex_session_routes_to_claude_not_codex(self) -> None:
        """The regression this script exists to prevent: GPT reviewing GPT."""
        proc, lines, _ = self.run_launcher(
            ["brief"], {"ANTHROPIC_BASE_URL": "http://127.0.0.1:8317"}
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["peer_cli"], "claude")
        self.assertEqual(payload["peer_family"], "claude")

    def test_claude_peer_does_not_inherit_the_claudex_proxy(self) -> None:
        """A peer left pointed at the proxy would be GPT again."""
        _, lines, _ = self.run_launcher(
            ["brief"], {"ANTHROPIC_BASE_URL": "http://127.0.0.1:8317"}
        )
        self.assertIn("base=unset", lines)

    def test_claude_target_loads_host_token_without_shell_path_setup(self) -> None:
        # Codex's shell finds the native CLI before the fish-installed wrapper.
        # Both review and catalog calls must still use the per-command token.
        for catalog, wrapper_on_path in ((False, False), (False, True),
                                         (True, False), (True, True)):
            with self.subTest(catalog=catalog, wrapper_on_path=wrapper_on_path), tempfile.TemporaryDirectory() as tmp:
                (Path(tmp) / "claude-oauth-token").write_text("fixture-oauth\n")
                stub = CATALOG_CLAUDE_STUB if catalog else CLAUDE_STUB
                stub += '\nprintf "oauth=%s\\n" "${CLAUDE_CODE_OAUTH_TOKEN:+present}" >>"$RECORD_FILE"\n'
                proc, lines, _ = self.run_launcher(
                    ["--from", "gpt", "--models" if catalog else "brief"],
                    {"XDG_CONFIG_HOME": tmp}, claude_stub=stub,
                    claude_wrapper_on_path=wrapper_on_path,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("oauth=present", lines)
                self.assertNotIn("fixture-oauth", proc.stdout + proc.stderr)

    def test_claudex_self_catalog_keeps_its_own_authentication(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "claude-oauth-token").write_text("fixture-host-oauth\n")
            stub = CATALOG_CLAUDE_STUB + '''
case "${CLAUDE_CODE_OAUTH_TOKEN:-}" in
    fixture-host-oauth) auth=host ;;
    fixture-caller-oauth) auth=caller ;;
    *) auth=other ;;
esac
printf 'auth=%s\\n' "$auth" >>"$RECORD_FILE"
'''
            proc, lines, _ = self.run_launcher(
                ["--models", "--include-self"],
                {"XDG_CONFIG_HOME": tmp,
                 "ANTHROPIC_BASE_URL": "http://127.0.0.1:8317",
                 "CLAUDE_CODE_OAUTH_TOKEN": "fixture-caller-oauth"},
                claude_stub=stub,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(lines, ["cli=claude base=unset", "auth=host",
                                 "cli=claude base=http://127.0.0.1:8317", "auth=caller"])

    def test_codex_session_routes_to_opencode_free_model(self) -> None:
        """--peer opencode asks one free OpenCode model, as an explicit route."""
        proc, lines, _ = self.run_launcher(
            ["--peer", "opencode", "--model", "opencode/test-free", "brief"],
            {"CODEX_THREAD_ID": "abc123"},
            opencode_stub=OPENCODE_STUB,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["peer_cli"], "opencode")
        self.assertEqual(payload["peer_family"], "unknown")
        self.assertEqual(payload["peer_model"], "opencode/test-free")
        self.assertIn("--agent plan", "\n".join(lines))
        self.assertIn("--format json", "\n".join(lines))

    def test_region_blocked_default_tries_the_next_ranked_model(self) -> None:
        catalog = {"data": [
            {"id": "first-free", "name": "First Free", "providerID": "opencode",
             "type": "chat", "status": "active", "enabled": True,
             "cost": [{"input": 0, "output": 0, "cache": {"read": 0, "write": 0}}]},
            {"id": "second-free", "name": "Second Free", "providerID": "opencode",
             "type": "chat", "status": "active", "enabled": True,
             "cost": [{"input": 0, "output": 0, "cache": {"read": 0, "write": 0}}]},
            {"id": "third-free", "name": "Third Free", "providerID": "opencode",
             "type": "chat", "status": "active", "enabled": True,
             "cost": [{"input": 0, "output": 0, "cache": {"read": 0, "write": 0}}]},
        ]}
        stub = f"""
if [ "$1" = api ]; then
    printf '%s\\n' '{json.dumps(catalog)}'
elif [ "$1" = run ]; then
    printf 'run:%s\\n' "$*" >>"$RECORD_FILE"
    case "$*" in
        *first-free*|*second-free*)
            printf '%s\\n' '{{"type":"error","error":{{"type":"provider.auth","message":"This model is not available in your country"}}}}'
            exit 1 ;;
        *)
            python3 -c 'import json,os; print(json.dumps({{"type":"text","part":{{"type":"text","text":os.environ["OPENCODE_ANSWER"]}}}}))' ;;
    esac
else
    exit 94
fi
"""
        cache = {
            "schema": 1,
            "availability": [
                {"id": "first-free", "name": "First Free"},
                {"id": "second-free", "name": "Second Free"},
                {"id": "third-free", "name": "Third Free"},
            ],
            "model_ids": ["first-free", "second-free", "third-free"],
            "refreshed_at": "2026-01-01T00:00:00+00:00",
            "intelligence_index_version": 5,
            "models": [
                {"id": "first-free", "display_name": "First Free",
                 "intelligence_index": 50},
                {"id": "second-free", "display_name": "Second Free",
                 "intelligence_index": 40},
                {"id": "third-free", "display_name": "Third Free",
                 "intelligence_index": 30},
            ],
        }
        proc, lines, _ = self.run_launcher(
            ["--peer", "opencode", "brief"], {"CODEX_THREAD_ID": "abc123"},
            opencode_stub=stub, opencode_aa_cache=cache,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["peer_model"], "opencode/third-free")
        self.assertEqual(sum(line.startswith("run:") for line in lines), 3)
        self.assertIn("region-blocked", proc.stderr)

    def test_default_runs_frontier_and_free_peer_and_returns_both(self) -> None:
        proc, lines, _ = self.run_launcher(
            ["brief"], {}, opencode_stub=OPENCODE_STUB, multi=True,
            opencode_aa_cache=FREE_CACHE,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        peers = json.loads(proc.stdout)["peers"]
        self.assertEqual([p["peer_cli"] for p in peers], ["codex", "opencode"])
        self.assertTrue(all(p["result"]["verdict"] == "challenges" for p in peers))

    def test_gpt_caller_gets_claude_plus_free_peer(self) -> None:
        proc, _, _ = self.run_launcher(
            ["--from", "gpt", "brief"], {}, opencode_stub=OPENCODE_STUB,
            multi=True, opencode_aa_cache=FREE_CACHE,
        )
        peers = json.loads(proc.stdout)["peers"]
        self.assertEqual([p["peer_cli"] for p in peers], ["claude", "opencode"])

    def test_multi_shares_stdin_material_with_both_peers(self) -> None:
        proc, lines, _ = self.run_launcher(
            ["--stdin", "--mode", "diff-review", "brief"], {},
            opencode_stub=OPENCODE_STUB, codex_stub=CODEX_STUB + RECORD_INPUT,
            multi=True, opencode_aa_cache=FREE_CACHE, input_text="the diff\n",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(json.loads(proc.stdout)["peers"]), 2)

    def test_failed_free_peer_does_not_fail_the_review(self) -> None:
        proc, _, _ = self.run_launcher(["brief"], {}, multi=True)  # no opencode CLI
        self.assertEqual(proc.returncode, 0, proc.stderr)
        peers = json.loads(proc.stdout)["peers"]
        self.assertEqual(peers[0]["peer_cli"], "codex")
        self.assertEqual(peers[1]["peer_cli"], "opencode")
        self.assertIn("error", peers[1])

    def test_hung_free_peer_is_killed_after_the_frontier_finishes(self) -> None:
        hung = OPENCODE_STUB.replace(
            'printf \'run:%s\\n\' "$*" >>"$RECORD_FILE"', "sleep 60")
        proc, _, _ = self.run_launcher(
            ["brief"], {"PEER_REVIEW_FREE_FLOOR": "2"}, opencode_stub=hung,
            multi=True, opencode_aa_cache=FREE_CACHE,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        peers = json.loads(proc.stdout)["peers"]
        self.assertEqual(peers[0]["peer_cli"], "codex")
        self.assertIn("timed out", peers[1]["error"])

    def test_excluded_free_model_is_skipped_by_default_selection(self) -> None:
        catalog = {"data": [
            {"id": f"{n}-free", "name": f"{n.title()} Free", "providerID": "opencode",
             "type": "chat", "status": "active", "enabled": True,
             "cost": [{"input": 0, "output": 0, "cache": {"read": 0, "write": 0}}]}
            for n in ("top", "next")]}
        stub = OPENCODE_STUB.replace(OPENCODE_CATALOG, json.dumps(catalog))
        cache = {**FREE_CACHE,
                 "availability": [{"id": f"{n}-free", "name": f"{n.title()} Free"}
                                  for n in ("next", "top")],
                 "model_ids": ["next-free", "top-free"],
                 "models": [{"id": "top-free", "display_name": "Top Free", "intelligence_index": 30},
                            {"id": "next-free", "display_name": "Next Free", "intelligence_index": 20}]}
        proc, _, _ = self.run_launcher(
            ["--peer", "opencode", "brief"],
            {"PEER_REVIEW_OPENCODE_EXCLUDE": "opencode/top-free"},
            opencode_stub=stub, opencode_aa_cache=cache,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["peer_model"], "opencode/next-free")

    def test_failed_frontier_peer_exits_nonzero_but_keeps_free_answer(self) -> None:
        proc, _, _ = self.run_launcher(
            ["brief"], {}, codex_stub="exit 1\n", opencode_stub=OPENCODE_STUB,
            multi=True, opencode_aa_cache=FREE_CACHE,
        )
        self.assertNotEqual(proc.returncode, 0)
        peers = json.loads(proc.stdout)["peers"]
        self.assertIn("error", peers[0])
        self.assertEqual(peers[1]["peer_cli"], "opencode")

    def test_explicit_peer_stays_single(self) -> None:
        proc, _, _ = self.run_launcher(["--peer", "claude", "brief"], {}, multi=True)
        self.assertEqual(json.loads(proc.stdout)["peer_cli"], "claude")

    def test_codex_can_explicitly_keep_claude_as_peer(self) -> None:
        """The previous Claude target remains available as an explicit route."""
        proc, _, _ = self.run_launcher(
            ["--peer", "claude", "brief"], {"CODEX_THREAD_ID": "abc123"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["peer_cli"], "claude")

    def test_codex_home_alone_does_not_imply_a_codex_session(self) -> None:
        """A shell that merely configures Codex is still Claude-served."""
        proc, _, _ = self.run_launcher(["brief"], {"CODEX_HOME": "/x/.codex"})
        self.assertEqual(json.loads(proc.stdout)["peer_cli"], "codex")

    def test_explicit_from_overrides_detection(self) -> None:
        proc, _, _ = self.run_launcher(
            ["--from", "gpt", "brief"],
            {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"},
        )
        self.assertEqual(json.loads(proc.stdout)["peer_cli"], "claude")

    def test_override_disagreeing_with_detection_is_flagged(self) -> None:
        """An unverifiable self-declaration can defeat the whole point."""
        proc, _, _ = self.run_launcher(
            ["--from", "gpt", "brief"],
            {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"},
        )
        payload = json.loads(proc.stdout)
        self.assertIn("routing_warning", payload)
        self.assertEqual(payload["caller_family"], "gpt")

    def test_agreeing_override_carries_no_warning(self) -> None:
        proc, _, _ = self.run_launcher(["--from", "claude", "brief"], {})
        self.assertNotIn("routing_warning", json.loads(proc.stdout))

    def test_unrelated_local_relay_is_not_treated_as_claudex(self) -> None:
        """Only the Claudex endpoint is GPT; other local relays are Claude."""
        proc, _, _ = self.run_launcher(
            ["brief"], {"ANTHROPIC_BASE_URL": "http://127.0.0.1:9999"}
        )
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["peer_cli"], "codex")
        self.assertNotIn("routing_warning", payload)

    def test_peer_runs_read_only_and_ephemeral(self) -> None:
        _, lines, _ = self.run_launcher(["brief"], {})
        self.assertIn("--sandbox", lines)
        self.assertIn("read-only", lines)
        self.assertIn("--ephemeral", lines)

    def test_peer_is_given_a_response_schema(self) -> None:
        _, lines, _ = self.run_launcher(["brief"], {})
        self.assertIn("--output-schema", lines)
        schema_path = lines[lines.index("--output-schema") + 1]
        self.assertTrue(schema_path)

    def test_codex_peer_defaults_to_gpt_6_luna(self) -> None:
        proc, lines, _ = self.run_launcher(["--from", "claude", "brief"], {})
        self.assertIn("-m", lines)
        self.assertEqual(lines[lines.index("-m") + 1], "gpt-6-luna")
        self.assertEqual(json.loads(proc.stdout)["peer_model"], "gpt-6-luna")

    def test_result_reports_which_model_answered(self) -> None:
        proc, lines, _ = self.run_launcher(["--model", "gpt-5.6-sol", "brief"], {})
        self.assertEqual(lines.count("-m"), 1)
        self.assertEqual(lines[lines.index("-m") + 1], "gpt-5.6-sol")
        self.assertEqual(json.loads(proc.stdout)["peer_model"], "gpt-5.6-sol")

    def test_falsification_field_survives_to_the_caller(self) -> None:
        proc, _, _ = self.run_launcher(["brief"], {})
        result = json.loads(proc.stdout)["result"]
        self.assertEqual(result["attempted_falsifications"], ["tried x"])

    def run_with_proxy_profile(
        self, args: list[str], *, proxy_listening: bool,
        env: dict[str, str] | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        """Run with a cliproxy profile and a local port that is open or closed."""
        with tempfile.TemporaryDirectory() as codex_home, \
                socket.socket() as listener:
            Path(codex_home, "cliproxy.config.toml").write_text(
                'model_provider = "p"\nmodel = "gpt-proxy-test"\n'
                '[model_providers.p]\nhttp_headers = { X = "secret" }\n')
            listener.bind(("127.0.0.1", 0))
            if proxy_listening:
                listener.listen()
            # A bound but non-listening socket refuses connections.
            port = listener.getsockname()[1]
            proc, lines, _ = self.run_launcher(args, {
                "CODEX_HOME": codex_home,
                "PEER_REVIEW_CODEX_PROXY": f"127.0.0.1:{port}",
                **(env or {}),
            })
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc, lines

    def test_codex_uses_cliproxy_profile_and_its_model_when_proxy_is_up(self) -> None:
        proc, lines = self.run_with_proxy_profile(["brief"], proxy_listening=True)
        self.assertEqual(lines[lines.index("-p") + 1], "cliproxy")
        self.assertNotIn("-m", lines)
        self.assertEqual(json.loads(proc.stdout)["peer_model"], "gpt-proxy-test")

    def test_codex_falls_back_without_profile_when_proxy_is_down(self) -> None:
        proc, lines = self.run_with_proxy_profile(["brief"], proxy_listening=False)
        self.assertNotIn("-p", lines)
        self.assertEqual(lines[lines.index("-m") + 1], "gpt-6-luna")
        self.assertEqual(json.loads(proc.stdout)["peer_model"], "gpt-6-luna")

    def test_explicit_model_wins_over_profile_model(self) -> None:
        proc, lines = self.run_with_proxy_profile(
            ["--model", "gpt-explicit", "brief"], proxy_listening=True)
        self.assertEqual(lines[lines.index("-p") + 1], "cliproxy")
        self.assertEqual(lines[lines.index("-m") + 1], "gpt-explicit")
        self.assertEqual(json.loads(proc.stdout)["peer_model"], "gpt-explicit")

    def test_profile_none_opts_out_by_flag_or_environment(self) -> None:
        for args, env in ((["--profile", "none", "brief"], {}),
                          (["brief"], {"PEER_REVIEW_CODEX_PROFILE": "none"})):
            with self.subTest(args=args, env=env):
                proc, lines = self.run_with_proxy_profile(
                    args, proxy_listening=True, env=env)
                self.assertNotIn("-p", lines)
                self.assertEqual(json.loads(proc.stdout)["peer_model"], "gpt-6-luna")

    def test_explicit_profile_is_passed_without_proxy_check(self) -> None:
        proc, lines = self.run_with_proxy_profile(
            ["--profile", "other", "brief"], proxy_listening=False)
        self.assertEqual(lines[lines.index("-p") + 1], "other")
        self.assertNotIn("-m", lines)
        # No other.config.toml: the model is the CLI's, not a guessed default.
        self.assertEqual(json.loads(proc.stdout)["peer_model"], "cli default")

    def test_claude_peer_gets_the_schema_inline_not_as_a_path(self) -> None:
        """Regression: a path made claude exit 1 on every peer call."""
        proc, lines, _ = self.run_launcher(["--from", "gpt", "brief"], {})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # The record is one line per argv entry and the schema spans lines,
        # so check where the inline JSON starts rather than reassembling it.
        schema_arg = lines[lines.index("--json-schema") + 1]
        self.assertNotEqual(schema_arg[:1], "/", "schema passed as a path")
        self.assertEqual(schema_arg.strip(), "{")
        self.assertIn("attempted_falsifications", "\n".join(lines))

    def test_claude_peer_defaults_to_sonnet_5_5(self) -> None:
        _, lines, _ = self.run_launcher(["--from", "gpt", "brief"], {})
        self.assertIn("--model", lines)
        self.assertEqual(lines[lines.index("--model") + 1], "claude-sonnet-5-5")

    def test_claude_peer_model_override_is_preserved(self) -> None:
        proc, lines, _ = self.run_launcher(
            ["--from", "gpt", "--model", "claude-sonnet-5", "brief"], {}
        )
        self.assertEqual(lines.count("--model"), 1)
        self.assertEqual(lines[lines.index("--model") + 1], "claude-sonnet-5")
        self.assertEqual(json.loads(proc.stdout)["peer_model"], "claude-fable-5")

    def test_claude_stdout_error_is_surfaced_on_nonzero_exit(self) -> None:
        """Real quota failures exit 1 with JSON on stdout and empty stderr.

        Previously the launcher deleted that JSON before parsing it, leaving
        only 'claude -p failed' and an empty stderr heading.
        """
        event = {
            "type": "result", "subtype": "success", "is_error": True,
            "api_error_status": 429, "result": "Synthetic model quota exhausted",
        }
        for payload in (event, [{"type": "system"}, event]):
            with self.subTest(event_array=isinstance(payload, list)):
                proc, _, _ = self.run_launcher(
                    ["--from", "gpt", "brief"], {},
                    claude_stub=f"printf '%s' '{json.dumps(payload)}'\nexit 1\n",
                )
                self.assertEqual(proc.returncode, 1)
                self.assertEqual(proc.stdout, "")
                self.assertIn("Synthetic model quota exhausted", proc.stderr)

    def test_claude_structured_error_details_are_surfaced(self) -> None:
        event = {
            "type": "result", "is_error": True,
            "subtype": "error_max_structured_output_retries",
            "errors": ["Synthetic schema validation failure"],
        }
        proc, _, _ = self.run_launcher(
            ["--from", "gpt", "brief"], {},
            claude_stub=f"printf '%s' '{json.dumps(event)}'\nexit 1\n",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("error_max_structured_output_retries", proc.stderr)
        self.assertIn("Synthetic schema validation failure", proc.stderr)

    def test_claude_nonzero_exit_cannot_be_reported_as_success(self) -> None:
        proc, _, _ = self.run_launcher(
            ["--from", "gpt", "brief"], {},
            claude_stub=CLAUDE_STUB + "\nexit 1\n",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, "")

    def test_claude_event_array_is_unwrapped(self) -> None:
        """claude --output-format json returns events, not one object."""
        proc, _, _ = self.run_launcher(["--from", "gpt", "brief"], {})
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["result"]["verdict"], "challenges")
        self.assertEqual(payload["peer_model"], "claude-fable-5")

    def test_multiple_usage_models_do_not_misreport_a_helper(self) -> None:
        usage = {"claude-haiku-helper": {"outputTokens": 1},
                 "claude-opus-5-5": {"outputTokens": 300}}
        event = json.dumps({"structured_output": json.loads(ANSWER), "modelUsage": usage})
        for requested in ("claude-opus-5-5", "opus"):
            with self.subTest(requested=requested):
                proc, _, _ = self.run_launcher(
                    ["--from", "gpt", "--model", requested, "brief"], {},
                    claude_stub=f"printf '%s' '{event}'\n",
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(json.loads(proc.stdout)["peer_model"], requested)

    def test_claude_peer_cannot_edit(self) -> None:
        _, lines, _ = self.run_launcher(["--from", "gpt", "brief"], {})
        self.assertIn("--disallowed-tools", lines)
        # The stub records the env probe after argv; drop that trailing line.
        denied = lines[lines.index("--disallowed-tools") + 1:-1]
        self.assertEqual(denied, ["Edit", "Write", "NotebookEdit"])

    def test_disallowed_tools_stays_last_so_it_swallows_nothing(self) -> None:
        """It is variadic: anything after it is eaten as a tool name.

        That is why the prompt goes on stdin rather than as a positional.
        """
        _, lines, _ = self.run_launcher(
            ["--from", "gpt", "--model", "m", "--cd", "/tmp", "brief"], {}
        )
        tail = lines[lines.index("--disallowed-tools"):]
        self.assertEqual(tail, ["--disallowed-tools", "Edit", "Write",
                                "NotebookEdit", "base=unset"])

    def test_peer_stderr_is_surfaced_on_failure(self) -> None:
        """An opaque failure is how the broken --json-schema flag survived."""
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            bin_dir = tmpdir / "bin"
            bin_dir.mkdir()
            write_executable(
                bin_dir / "codex",
                'printf \'quota exhausted, try later\\n\' >&2\nexit 1\n',
            )
            proc = subprocess.run(
                [str(LAUNCHER), "brief"],
                capture_output=True,
                text=True,
                env={
                    "PATH": f"{bin_dir}:{os.environ['PATH']}",
                    "HOME": str(tmpdir),
                },
                stdin=subprocess.DEVNULL,
                timeout=60,
            )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("quota exhausted", proc.stderr)

    def test_rejects_unknown_mode(self) -> None:
        proc, _, _ = self.run_launcher(["--mode", "bogus", "brief"], {})
        self.assertEqual(proc.returncode, 1)
        self.assertIn("unknown mode", proc.stderr)

    def test_requires_a_brief(self) -> None:
        proc, _, _ = self.run_launcher([], {})
        self.assertEqual(proc.returncode, 1)

    def test_missing_peer_cli_fails_loudly(self) -> None:
        """A PATH carrying the shell utilities but neither peer CLI."""
        with tempfile.TemporaryDirectory() as tmp:
            utils = Path(tmp) / "utils"
            utils.mkdir()
            for tool in ("grep", "mktemp", "rm", "cat", "python3"):
                resolved = shutil.which(tool)
                self.assertIsNotNone(resolved, f"{tool} missing from PATH")
                (utils / tool).symlink_to(resolved)

            proc = subprocess.run(
                [str(LAUNCHER), "brief"],
                capture_output=True,
                text=True,
                env={"PATH": str(utils), "HOME": tmp},
                stdin=subprocess.DEVNULL,
                timeout=60,
            )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("not installed", proc.stderr)


class PeerReviewWiringTests(unittest.TestCase):
    def test_piped_diff_examples_opt_in_to_stdin(self) -> None:
        for name in ("super-review", "understanding-prs-for-approval"):
            with self.subTest(agent=name):
                text = (REPO / "coding-agents" / "source" / f"{name}.md").read_text()
                self.assertIn("| peer-review --stdin --mode diff-review", text)

    def test_shared_instructions_warn_about_harness_routing(self) -> None:
        text = SHARED_AGENTS.read_text()
        self.assertIn("peer-review", text)
        self.assertIn("serving model", text)

    def test_role_symlinks_the_launcher_onto_path(self) -> None:
        text = ROLE_TASKS.read_text()
        self.assertIn("scripts/peer-review", text)
        self.assertIn("~/.local/bin/peer-review", text)

    def test_gate_workflows_invoke_the_launcher(self) -> None:
        source = REPO / "coding-agents" / "source"
        for name in (
            "ic",
            "super-review",
            "deploy-prep",
            "release-prep",
            "understanding-prs-for-approval",
        ):
            with self.subTest(agent=name):
                self.assertIn(
                    "peer-review", (source / f"{name}.md").read_text()
                )

    def test_specialist_reviewers_stay_single_model(self) -> None:
        """One peer call at the orchestrator; the fleet does not fan out."""
        source = REPO / "coding-agents" / "source"
        for name in (
            "reviewer",
            "security-reviewer",
            "performance-reviewer",
            "simplicity-reviewer",
            "test-quality-reviewer",
            "murphyjitsu-reviewer",
            "consistency-reviewer",
            "production-readiness",
        ):
            with self.subTest(agent=name):
                self.assertNotIn(
                    "peer-review", (source / f"{name}.md").read_text()
                )


if __name__ == "__main__":
    unittest.main()
