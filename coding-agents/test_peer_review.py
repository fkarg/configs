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

# Real agy ignores stdin unless it gets stream-json input, and answers with
# NDJSON events whose last "result" event carries the envelope.
AGY_STUB = f"""
printf 'agy:%s\\n' "$@" >>"$RECORD_FILE"
printf 'agy-cwd:%s\\n' "$(pwd -P)" >>"$RECORD_FILE"
printf 'agy-relay:%s\\n' "${{CLOUD_CODE_URL:-unset}}" >>"$RECORD_FILE"
case "$*" in
    *"--input-format stream-json"*) ;;
    *) printf 'stdin would be ignored\\n' >&2; exit 98 ;;
esac
python3 -c '
import json, os, sys
message = json.loads(sys.stdin.readline())
assert message["event"] == "user" and message["message"]["role"] == "user"
text = message["message"]["content"]
open(os.environ["RECORD_FILE"], "a").write("prompt:" + text + "\\n")
material = text.split("into unverified.", 1)[1].strip()
open(os.environ["RECORD_FILE"] + ".agy-material", "w").write(material)
open(os.environ["RECORD_FILE"], "a").write("material:" + material + "\\n")
'
printf '%s\\n' '{{"event":"init"}}'
printf '%s\\n' '{{"event":"result","result":{{"status":"SUCCESS","response":"","structured_output":{ANSWER}}}}}'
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
            proc, _, _ = self.run_launcher(["--peer", "codex", "brief"], env, codex_stub="exit 1\n")
            self.assertEqual(proc.returncode, 1)
            proc, _, _ = self.run_launcher(
                ["--peer", "codex", "--models"], env, codex_stub=CATALOG_CODEX_STUB,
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
                ["--peer", "codex", "brief"], env, codex_stub=CODEX_STUB.replace(ANSWER, json.dumps(answer)),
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
        for family in ("claude", "agy", "codex"):
            with self.subTest(peer=family):
                proc, _, _ = self.run_launcher(
                    ["--peer", family, "brief"], {}, open_stdin=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_material_requires_explicit_input(self) -> None:
        for family in ("claude", "agy", "codex"):
            for explicit in (False, True):
                with self.subTest(peer=family, explicit=explicit):
                    args = ["--peer", family, "brief"]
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
            for family in ("claude", "agy", "codex"):
                for flag in ("-f", "--file"):
                    with self.subTest(peer=family, flag=flag):
                        proc, lines, _ = self.run_launcher(
                            ["--peer", family, flag, str(path), "brief"], {},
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
            for family in ("claude", "agy", "codex"):
                for stdin_first in (False, True):
                    with self.subTest(peer=family, stdin_first=stdin_first):
                        inputs = ["--stdin", "-f", str(path)] if stdin_first else [
                            "-f", str(path), "--stdin",
                        ]
                        proc, lines, _ = self.run_launcher(
                            ["--peer", family, *inputs, "brief"], {},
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
            for family in ("claude", "agy", "codex"):
                with self.subTest(peer=family):
                    proc, lines, _ = self.run_launcher(
                        ["--peer", family, "-f", str(first), "--stdin",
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
                ["--peer", "codex", "-f", str(first), "-f", str(second), "brief"],
                {}, open_stdin=True,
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
            open_stdin=True,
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

    def test_agy_model_listing_parses_ids_and_names(self) -> None:
        stub = """[ "$*" = models ] || exit 99
printf 'Fetching available models...\\ngemini-x\\tGemini X\\n'
"""
        proc, _, _ = self.run_launcher(["--models"], {}, agy_stub=stub)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["target"], {
            "cli": "agy", "models": [{"id": "gemini-x", "display_name": "Gemini X"}]})

    def test_terminal_include_self_lists_both_harnesses(self) -> None:
        for options, target, own in ((["--peer", "codex"], "codex", "claude"),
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
        agy_stub: str = AGY_STUB,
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
            write_executable(bin_dir / "agy", agy_stub)

            # Prepend the stubs to the real PATH: this host is NixOS, so
            # /usr/bin carries no coreutils and a synthetic PATH loses grep.
            env = {
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "HOME": str(tmpdir),
                "RECORD_FILE": str(record),
            }
            env.update(env_overrides)
            if "PATH_PREFIX" in env:
                env["PATH"] = f'{env.pop("PATH_PREFIX")}:{env["PATH"]}'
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

    def test_default_asks_other_families_but_never_codex(self) -> None:
        for env, expected in (
            ({}, ["agy"]),
            ({"CODEX_THREAD_ID": "abc"}, ["claude", "agy"]),
            ({"ANTHROPIC_BASE_URL": "http://127.0.0.1:8317"}, ["claude", "agy"]),
            ({"ANTIGRAVITY_CONVERSATION_ID": "abc"}, ["claude"]),
        ):
            with self.subTest(env=env):
                proc, _, _ = self.run_launcher(["brief"], env, multi=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                peers = json.loads(proc.stdout)["peers"]
                self.assertEqual([p["peer_cli"] for p in peers], expected)
                self.assertTrue(all(p["result"]["verdict"] == "challenges" for p in peers))
                self.assertNotIn(peers[0]["caller_family"],
                                 [p["peer_family"] for p in peers])

    def test_agy_peer_is_read_only_and_reads_material_from_stdin(self) -> None:
        with tempfile.TemporaryDirectory() as workdir:
            proc, lines, _ = self.run_launcher(
                ["--peer", "agy", "--stdin", "--cd", workdir, "brief"], {},
                input_text="the diff")
            self.assertIn(f"agy-cwd:{os.path.realpath(workdir)}", lines)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["peer_model"], "gemini-4-neon-high")
        self.assertEqual(payload["peer_family"], "gemini")
        self.assertEqual(lines[lines.index("agy:--mode") + 1], "agy:plan")
        for flag in ("agy:--sandbox", "agy:--no-server"):
            self.assertIn(flag, lines)
        self.assertNotIn("agy:--dangerously-skip-permissions", lines)
        # Plan mode and the sandbox did not stop a real agy from writing.
        settings = json.loads(lines[lines.index("agy:--settings") + 1].removeprefix("agy:"))
        for rule in ("write_file(*)", "command(*)"):
            self.assertIn(rule, settings["permissions"]["deny"])
        self.assertIn("material:the diff", lines)

    def test_agy_peer_uses_the_relay_wrapper_without_shell_path_setup(self) -> None:
        """Only the native agy is on PATH; the call must still hit the relay."""
        with tempfile.TemporaryDirectory() as config, \
                tempfile.TemporaryDirectory() as tools:
            token = Path(config, "cliproxyapi", "agy-relay-token")
            token.parent.mkdir()
            token.write_text("fixture-relay-token\n")
            write_executable(Path(tools, "nc"), "exit 0\n")
            proc, lines, _ = self.run_launcher(
                ["--peer", "agy", "brief"],
                {"XDG_CONFIG_HOME": config, "PATH_PREFIX": tools})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(any(line.startswith("agy-relay:http://127.0.0.1:8317/agy/")
                            for line in lines), lines)
        self.assertNotIn("fixture-relay-token", proc.stdout + proc.stderr)

    def test_agy_refuses_material_it_would_truncate(self) -> None:
        proc, lines, _ = self.run_launcher(
            # Under the limit as text, over it once newlines are escaped.
            ["--peer", "agy", "--stdin", "brief"], {}, input_text="x\n" * 70_000)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("too large for agy", proc.stderr)
        self.assertEqual(lines, [])

    def test_agy_malformed_output_fails_without_a_traceback(self) -> None:
        proc, _, _ = self.run_launcher(
            ["--peer", "agy", "brief"], {}, agy_stub="printf '{cut off'\n")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("invalid JSON", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_agy_structured_error_is_surfaced(self) -> None:
        event = json.dumps({"event": "result",
                            "result": {"status": "ERROR", "error": "quota gone"}})
        for status in (0, 1):
            with self.subTest(status=status):
                proc, _, _ = self.run_launcher(
                    ["--peer", "agy", "brief"], {},
                    agy_stub=f"printf '%s' '{event}'\nexit {status}\n")
                self.assertEqual(proc.returncode, 1)
                self.assertEqual(proc.stdout, "")
                self.assertIn("quota gone", proc.stderr)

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

    def test_multi_shares_stdin_material_with_both_peers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            record = Path(tmp) / "record"
            proc, _, _ = self.run_launcher(
                ["--from", "gpt", "--stdin", "--mode", "diff-review", "brief"],
                {"RECORD_FILE": str(record)},
                claude_stub=CLAUDE_STUB + 'cat >"$RECORD_FILE.claude-stdin"\n',
                multi=True, input_text="the diff",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(Path(f"{record}.agy-material").read_text(), "the diff")
            self.assertTrue(Path(f"{record}.claude-stdin").read_text().endswith("the diff"))

    def test_one_failed_peer_is_reported_but_not_fatal(self) -> None:
        for stubs, failed in (({"claude_stub": "exit 1\n"}, 0),
                              ({"agy_stub": "exit 1\n"}, 1)):
            with self.subTest(stubs=stubs):
                proc, _, _ = self.run_launcher(
                    ["--from", "gpt", "brief"], {}, multi=True, **stubs)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                peers = json.loads(proc.stdout)["peers"]
                self.assertIn("error", peers[failed])
                self.assertIn("result", peers[1 - failed])

    def test_unavailable_relay_fails_with_reason_and_fallback(self) -> None:
        """A Claude caller has only agy, so a dead tunnel leaves no peer."""
        with tempfile.TemporaryDirectory() as config, \
                tempfile.TemporaryDirectory() as tools:
            token = Path(config, "cliproxyapi", "agy-relay-token")
            token.parent.mkdir()
            token.write_text("fixture-relay-token\n")
            # Only the relay port is closed; the block proxy still listens.
            write_executable(Path(tools, "nc"), 'case "$*" in *8317) exit 1 ;; esac\n')
            proc, lines, _ = self.run_launcher(
                ["brief"], {"XDG_CONFIG_HOME": config, "PATH_PREFIX": tools}, multi=True)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("start the relay tunnel", json.loads(proc.stdout)["peers"][0]["error"])
        self.assertIn("fresh-context subagent", proc.stderr)
        self.assertEqual(lines, [])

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
        self.assertEqual(json.loads(proc.stdout)["caller_family"], "claude")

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
        self.assertEqual(payload["caller_family"], "claude")
        self.assertNotIn("routing_warning", payload)

    def test_peer_runs_read_only_and_ephemeral(self) -> None:
        _, lines, _ = self.run_launcher(["--peer", "codex", "brief"], {})
        self.assertIn("--sandbox", lines)
        self.assertIn("read-only", lines)
        self.assertIn("--ephemeral", lines)

    def test_peer_is_given_a_response_schema(self) -> None:
        _, lines, _ = self.run_launcher(["--peer", "codex", "brief"], {})
        self.assertIn("--output-schema", lines)
        schema_path = lines[lines.index("--output-schema") + 1]
        self.assertTrue(schema_path)

    def test_codex_peer_defaults_to_gpt_6_luna(self) -> None:
        proc, lines, _ = self.run_launcher(["--peer", "codex", "brief"], {})
        self.assertIn("-m", lines)
        self.assertEqual(lines[lines.index("-m") + 1], "gpt-6-luna")
        self.assertEqual(json.loads(proc.stdout)["peer_model"], "gpt-6-luna")

    def test_result_reports_which_model_answered(self) -> None:
        proc, lines, _ = self.run_launcher(["--peer", "codex", "--model", "gpt-5.6-sol", "brief"], {})
        self.assertEqual(lines.count("-m"), 1)
        self.assertEqual(lines[lines.index("-m") + 1], "gpt-5.6-sol")
        self.assertEqual(json.loads(proc.stdout)["peer_model"], "gpt-5.6-sol")

    def test_falsification_field_survives_to_the_caller(self) -> None:
        proc, _, _ = self.run_launcher(["brief"], {})
        result = json.loads(proc.stdout)["result"]
        self.assertEqual(result["attempted_falsifications"], ["tried x"])

    def run_with_profile(
        self, args: list[str], env: dict[str, str] | None = None,
    ) -> tuple[dict, list[str]]:
        with tempfile.TemporaryDirectory() as codex_home:
            Path(codex_home, "cliproxy.config.toml").write_text(
                'model_provider = "p"\nmodel = "gpt-proxy-test"\n'
                '[model_providers.p]\nhttp_headers = { X = "secret" }\n')
            proc, lines, _ = self.run_launcher(
                ["--peer", "codex", *args], {"CODEX_HOME": codex_home, **(env or {})})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout), lines

    def test_existing_profile_is_not_used_unless_requested(self) -> None:
        """An auto-selected profile once named a model the proxy no longer had."""
        payload, lines = self.run_with_profile(["brief"])
        self.assertNotIn("-p", lines)
        self.assertEqual(payload["peer_model"], "gpt-6-luna")

    def test_requested_profile_answers_with_its_own_model(self) -> None:
        for args, env in ((["--profile", "cliproxy", "brief"], {}),
                          (["brief"], {"PEER_REVIEW_CODEX_PROFILE": "cliproxy"})):
            with self.subTest(args=args):
                payload, lines = self.run_with_profile(args, env)
                self.assertEqual(lines[lines.index("-p") + 1], "cliproxy")
                self.assertNotIn("-m", lines)
                self.assertEqual(payload["peer_model"], "gpt-proxy-test")

    def test_explicit_model_wins_over_profile_model(self) -> None:
        payload, lines = self.run_with_profile(
            ["--profile", "cliproxy", "--model", "gpt-explicit", "brief"])
        self.assertEqual(lines[lines.index("-m") + 1], "gpt-explicit")
        self.assertEqual(payload["peer_model"], "gpt-explicit")

    def test_profile_none_overrides_the_environment(self) -> None:
        payload, lines = self.run_with_profile(
            ["--profile", "none", "brief"], {"PEER_REVIEW_CODEX_PROFILE": "cliproxy"})
        self.assertNotIn("-p", lines)
        self.assertEqual(payload["peer_model"], "gpt-6-luna")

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

    def test_claude_peer_defaults_to_opus_5_6(self) -> None:
        _, lines, _ = self.run_launcher(["--from", "gpt", "brief"], {})
        self.assertIn("--model", lines)
        self.assertEqual(lines[lines.index("--model") + 1], "claude-opus-5-6")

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
                [str(LAUNCHER), "--peer", "codex", "brief"],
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
                [str(LAUNCHER), "--peer", "codex", "brief"],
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
