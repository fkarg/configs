# coding-agents

Shared subagent / custom-agent definitions, synced across the four coding-agent
CLIs (OpenCode, Claude Code, Codex, GitHub Copilot CLI) by the `coding_agents`
Ansible role (`ansible/roles/coding_agents/`).

## Layout

```
source/<name>.md        canonical, opencode-flavored frontmatter (hand-edit here)
build.py                renders per-tool variants under generated/ (gitignored)
generated/              built each ansible run — do not edit
configs/<tool>/         curated global settings, synced to ~/.<tool> (see below)
merge_codex_config.py   overlays curated codex prefs onto its local config.toml
```

Most sources are subagents. `mode: primary` sources additionally get a Skill
variant (Claude Code / Codex / Pi) so interactive workflows can run in the main
thread. `mode: skill` sources are *pure* skills — guidance the main agent loads
while doing the work itself (e.g. `writing-tests`) — and emit no agent files;
the ansible role also skips them for opencode, which has no skill concept.
## Workflow sources and overlap

The local workflows are the source of truth; upstream releases are reading
material, not update targets. An earlier review compared Superpowers v7.0.2,
but its parallel skill set was removed in favor of the existing workflows.
[`source/systematic-debugging.md`](source/systematic-debugging.md) is the
only retained standalone guide from that review.
The managed Claude plugin is disabled.

Keep behavior with its existing owner: design discovery in [`grill-me`](source/grill-me.md),
issue-to-PR work in [`ic`](source/ic.md), test practice in [`writing-tests`](source/writing-tests.md),
and review/delivery in [`super-review`](source/super-review.md) and [`deliver`](source/deliver.md).
Brainstorming, planning, delegation, review requests, and branch handling stay
inside those workflows and the shared instructions. The useful test-first
sequence now lives in `writing-tests`; `systematic-debugging` remains separate
for unfamiliar failures outside IC.
Before adding a separate skill, check whether it duplicates one of these or
the shared instructions. Fold useful missing details into the existing owner;
keep a standalone skill only when it has a distinct trigger and adds behavior
those workflows do not cover. Don't create scratch paths just to match upstream.

Keep workflow guidance in the existing local skills; do not mirror upstream
skill inventories.

Mutation testing beyond the focused mutation checks in `writing-tests` may be
useful for test suites, but its runtime and maintenance cost need evaluation;
defer broader adoption until there is a concrete case for it.

## Grill Me: decision discovery and implementation

[`source/grill-me.md`](source/grill-me.md) is the canonical pure skill for
an ongoing research/design workstream with close user oversight. It combines
dependency-frontier rounds, independently generated peer options, and durable capture so decisions survive
long sessions and become individually accepted implementation tasks. The main
session keeps interviewing and the architecture overview while orchestrating
small, constrained steps. It retains IC's exploration, external research,
planning, and review depth. IC is a mostly autonomous full process taking a single
task through exploration and a few manual decisions to implementation and PR;
grill-me keeps developing the workstream as individual steps finish.
"Branches" here means **decision branches**, not Git branches.

See the source for the interview and handoff protocol. Captures live in
`docs/brainstorms/YYYY-MM-DD-topic.md`; after implementation, lasting what/why
belongs in relevant maintained docs as well. Keep detailed captures by default,
and commit them before optional removal so Git history preserves the process.

## Codex account switching

`scripts/codex-account` snapshots file-based Codex credentials into
`~/.codex/account-auth/<profile>/auth.json` and swaps the active
`~/.codex/auth.json` between profiles. The `coding_agents` role links it to
`~/.local/bin/codex-account` and links `configs/codex/prompts/account.md` to
`~/.codex/prompts/account.md`, giving a slash-menu entry as `/prompts:account`.

Initial setup:

```sh
codex-account save personal
codex-account login business
codex-account use personal
```

Use `codex-account use personal` or `codex-account use business` to switch.
Restart the Codex CLI / IDE session after switching so the process reloads the
new credentials.

## GPT-5.6 in Claude Code (`claudex`)

On `caeli` and `jolly`, the `coding_agents` role installs a pinned CLIProxyAPI
release and the `claudex` launcher. `claudex` keeps the normal Claude Code
harness but routes its model tiers through a loopback-only proxy:

- Opus -> GPT-5.6 Sol
- Sonnet -> GPT-5.6 Terra
- Haiku -> GPT-5.6 Luna

Each host needs its own one-time Codex OAuth login:

```sh
claudex --login
claudex
```

The OAuth state and generated local proxy key stay under
`~/.config/cliproxyapi/` and are never synced. Plain `claude` and `codex` remain
unchanged. CLIProxyAPI is a third-party compatibility layer, so a Claude Code or
Codex protocol change may require bumping the pinned proxy release and rerunning
the role.

## Peer reviews

`peer-review` asks two independent peers in parallel by default and returns
`{"peers": [frontier, opencode]}`: the frontier peer of the other family
(Claude sessions get Codex, GPT sessions get Claude) plus the best free OpenCode
model. A failed OpenCode peer becomes an `error` entry; a failed frontier peer
exits nonzero but still prints the other answer. The frontier peer has no time limit; a still-running OpenCode peer is stopped at `max(180s, 1.4·T + 63s)` after start (T = frontier runtime; +75% at 3 min, tapering to +40%) and reported as a timeout error. `--single` asks only the
frontier peer, and `--peer`/`--model` select exactly one peer (old output
shape). Each peer's review is saved under its own ID. Free OpenCode models may
log prompts: a repository that must not send material to them should say so in
its AGENTS.md. Bare calls ignore stdin; supporting material is explicit:

```sh
peer-review --mode premise "Do we need a cache for this latency target?"
peer-review --mode design -f design.md "Review the proposed design"
git diff | peer-review --stdin --mode diff-review "Intent: add CLI help"
git diff | peer-review --stdin --mode diff-review --lens murphyjitsu-reviewer "Intent: add CLI help"
git diff | peer-review -f design.md --stdin -f notes.md "Review this change"
peer-review --models
peer-review --models --include-self
peer-review --peer claude --mode diff-review --stdin "Intent: ..."
peer-review --recent
peer-review --recent 10 --all
peer-review --show <ID-from-recent>
```

`--lens NAME` (diff-review only) replaces the generic correctness/simplicity
task with the method of reviewer agent `source/NAME.md`, minus its report
format, so cross-model and same-model passes share one prompt. Saved reviews
record the lens and `--recent` shows it as `diff-review[NAME]`.

`--stdin` waits for EOF; `-f/--file` is repeatable. Files and stdin combine in
command-line order, with a newline between inputs.
Model listing uses the native catalog without a review inference. For OpenCode,
it asks the local OpenCode service for active, enabled chat models with zero
input, output, and cache prices. It matches exact normalized display names to
Artificial Analysis model names; ambiguous and unmatched entries remain
unranked. The free API exposes its broad Intelligence Index, not the dedicated
Coding Agent Index, so the score is only a rough model-quality signal.
`--include-self` adds the detected caller harness's catalog. `--from` declares
the serving family; `--peer` selects the target CLI directly.
OpenCode's catalog identifies its provider but not the underlying model family,
so its result reports `peer_family: "unknown"`. If the top-ranked model is
region-blocked, the launcher tries the next scored free model.
`PEER_REVIEW_OPENCODE_EXCLUDE` (comma-separated model IDs) removes models from
default selection.

The Codex peer runs through the local CLIProxyAPI when it is available: if
`$CODEX_HOME/cliproxy.config.toml` (default `~/.codex`) exists and
`127.0.0.1:8317` accepts a TCP connection, `peer-review` passes
`codex exec -p cliproxy` and omits `-m`, so the profile's `model` answers and is
reported as `peer_model`. The check only opens the port; it sends no request
and no key. Otherwise Codex runs as before with `gpt-6-luna`. `--model` still
wins over the profile's model. `--profile NAME` (or `PEER_REVIEW_CODEX_PROFILE`)
selects another profile; `none` disables the profile. `PEER_REVIEW_CODEX_PROXY`
changes the checked address.

Artificial Analysis data is fetched in bulk only when the available free-model
set changes and is cached under `catalog/free-models.json` inside the local
peer-review cache. The cached index version and retrieval time appear in
`--models` output. The key comes from `ARTIFICIALANALYSIS_API_KEY` or the local
file `~/.config/peer-review-aanalysis`; use `PEER_REVIEW_AA_KEY_FILE` to point
elsewhere. Neither the key nor score cache belongs in this public repository.

Successful reviews are saved before stdout is printed, so a response piped through
`tail` or truncated by a tool can be recovered without another model call.
`--recent [N]` lists the newest reviews (default five) for the current Git
repository, including from its subdirectories. Outside Git it filters by the
current directory. Linked worktrees have separate checkout scopes.
Use `--cd DIR` to select the repository/directory and `--all`
to list across repositories. Entries show an ID, UTC completion time, directory,
mode, answering model, brief and a short outcome. Listings are summaries;
`--show ID` reproduces the full original JSON response, including provenance and
falsification attempts. Both commands work without a peer CLI and ignore stdin.
Read the complete response before drawing conclusions.

The local cache is `${XDG_CACHE_HOME:-$HOME/.cache}/peer-review`, outside Git.
Each review has an atomic JSON file with private permissions. The brief and
answer are retained; supplied files and stdin are not stored separately (the
answer can quote them). Failed reviews and the Claude/Codex model catalogs are
not saved. OpenCode's Artificial Analysis score cache lives in a separate
subdirectory and does not appear in review history.
A retrieval command with the exact ID is printed to stderr. Cache write failures
warn without discarding the peer's answer. There is no automatic expiration;
remove the cache directory to clear the history.
Recent listings warn and skip unreadable or invalid JSON cache files.

Run launcher contract tests with
`python3 -m unittest discover -s coding-agents -p test_peer_review.py`.

Peer-review calls are pre-authorized in the shared Claude and Codex command
allowlists. Claude's `autoMode.environment` also declares the user's authenticated
Anthropic and OpenAI inference services trusted for repository source, diffs,
design notes and review context, including confidential material. This addresses
the classifier's external-destination check when a call still reaches it;
`autoMode.allow` alone cannot override its hard data-exfiltration rule. Secrets
and files covered by the existing deny rules remain excluded.

Claude target calls use the sibling `scripts/claude` OAuth wrapper explicitly,
including model discovery, so they work without fish's PATH setup. The wrapper
loads the per-host token only into Claude's process; self-model discovery keeps
the caller's command and provider environment.

Prefer the installed `peer-review` command on PATH. The relative spellings
`scripts/peer-review` and `./scripts/peer-review` are also allowed. Absolute paths
need their own matching rules. Use `--cd` instead of directory-changing wrappers
and `-f` or a simple `git diff | peer-review --stdin ...` pipeline for material.
Shell substitutions, redirects and arbitrary interpreter wrappers can prevent
command rules from matching. Apply Claude settings through the role (or
`merge_claude_settings.py`) and restart sessions after changing permissions;
Codex loads its shared rules directory at startup.

## Global tool settings (`configs/`)

Each tool's global config splits into two layers:

- **Curated, machine-independent prefs** — model, status line, permission
  *allowlists*, plugins. Tracked in `configs/<tool>/`.
- **Host-specific / secret state** — trusted project paths, providers, the
  logged-in identity, auth tokens. These stay in each tool's own local file and
  are **never** tracked (this repo is public). Auth is per-machine: log in once
  per host (`codex login`, etc.).

| Tool     | Tracked (curated)        | Synced to                          | Mechanism               | Local-only (untracked)                            |
| -------- | ------------------------ | ---------------------------------- | ----------------------- | ------------------------------------------------- |
| Claude   | `claude/settings.json`   | `~/.claude/settings.json`          | merge                   | installer-owned hooks and local settings           |
| OpenCode | `opencode/opencode.json`, `opencode/tui.json`, `opencode/plugins/` | `~/.config/opencode/` | symlink | env-var secrets |
| Copilot  | `copilot/settings.json`  | `~/.copilot/settings.json`         | symlink                 | `~/.copilot/config.json` (trustedFolders, login)  |
| Codex    | `codex/shared.toml`, `codex/rules/` | `~/.codex/config.toml`, `~/.codex/rules/` | merge + directory symlink | the rest of `~/.codex/config.toml` |
| Pi        | `pi/shared.json`, `pi/provider-failover.json`, `pi/extensions/`, `pi/powerline-footer/` | `~/.pi/agent/`             | merge + symlinked extensions/theme | `auth.json`, sessions, trust, local settings      |

Symlinks work for tools that only read the file or write it in place. **Codex is
different**: it atomically rewrites `~/.codex/config.toml` (a `rename()` that
clobbers a symlink) and mixes host state into it. So instead of a symlink,
`merge_codex_config.py` overlays just the keys from `codex/shared.toml` onto the
codex-owned local file, leaving trusted projects / `oss_provider` / nux intact.
Edit shared codex prefs in `codex/shared.toml`, then re-run the role to apply.

Persisted Codex command-approval rules are the exception: `codex/rules/` is
symlinked as the whole `~/.codex/rules` directory. This keeps local approval
additions bidirectionally synced through Git, including when Codex atomically
replaces `default.rules`. On a machine with an existing `~/.codex/rules`
directory, the role preserves it by default. Pass `-e confirm_overwrite=true`
to replace it with the managed symlink; this remains non-destructive in check
mode.

OpenCode's TUI customization is separate from its main `opencode.json`; edit
`opencode/tui.json` and local plugins under `opencode/plugins/`. The tracked
statusline plugin renders an additive bottom bar because OpenCode currently
exposes `app_bottom` and prompt/sidebar slots, but not a replaceable native
session footer slot.

Pi is also merge-based for settings because `~/.pi/agent/settings.json` stores
login-independent but machine-owned state such as enabled models and changelog
counters. Shared Pi defaults live in `pi/shared.json`; local extensions are
symlinked into `~/.pi/agent/extensions/`. Package-specific theme overrides, such
as `pi-powerline-footer/theme.json`, are symlinked under that same extension
tree.

### Shared cross-tool prefs (`configs/shared/AGENTS.md`)

One source of global working-style preferences, symlinked into every tool's
global instructions file: `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, and
`~/.config/opencode/AGENTS.md` (Codex and OpenCode auto-load a global
`AGENTS.md`; Claude uses `CLAUDE.md`). Edit it in one place and all three pick
it up on the next role run. This repo is public — keep it free of host-specific
or secret content.

## Writing prompt rules

Applies to `source/*.md` and `configs/shared/AGENTS.md` alike. Every line is read
on every run, and low-value rules cost more than tokens: they dilute the ones that
matter, and literal-minded models over-apply them.

- **A rule must earn its tokens.** Add one for a failure that actually happens,
  ideally with evidence (an incident, or a grep of past transcripts under
  `~/.claude/projects/` and `~/.codex/sessions/`). Don't add one for a failure the
  model doesn't exhibit.
- **Say it once.** Global rules in `configs/shared/AGENTS.md` reach every agent;
  don't restate them in an agent, only add what is specific to its step.
- **Specific habits, not generic exhortation.** "Reproduce on the base commit before
  calling a failure pre-existing" changes behavior; "double-check your work" adds
  cost without it. Give the *why* in a clause when it isn't obvious.
- **Prune.** When editing, cut what no longer pulls its weight.

## Workflow references and decision history

This repository records durable choices made in prior workflow discussions.
The tracked instructions linked below are the durable record.
The July 2026 discussion led to a focused reviewer set, independent peer
checks at consequential decision points, and simpler orchestration. Those
choices now live in [`ic`](source/ic.md), [`super-review`](source/super-review.md),
[`grill-me`](source/grill-me.md), and the shared peer-review instructions.
Later reviews of test guidance are reflected in [`writing-tests`](source/writing-tests.md).
The November 2026 discussion about moving reusable guidance out of the global
prompt while keeping workflow purposes distinct is reflected in
[`configs/shared/AGENTS.md`](configs/shared/AGENTS.md), [`grill-me`](source/grill-me.md),
and [`ic`](source/ic.md).

These sources inform the workflow design; local instructions remain
authoritative:

- [Harness, Loop, Graph: The 3 Layers That Decide If Your AI Agent Works](https://x.com/0xWhitemon/status/2119430401701621865) is practical writing about separating the agent environment, feedback checks, and workflow coordination.
- [Effective context engineering for AI agents](https://www.anthropic.com/research/effective-context-engineering-for-ai-agents) discusses concise, task-relevant context and progressive retrieval.
- Official skill references: [OpenAI's skill authoring guide](https://developers.openai.com/plugins/build/skills), [Codex skills documentation](https://developers.openai.com/codex/skills), and [Anthropic's skill authoring best practices](https://platform.claude.com/docs/en/agents-and-tools/agent-skills/best-practices).
- [When AIs Judge AIs](https://arxiv.org/abs/2508.02994) surveys agent-as-a-judge methods; [Bias in the Loop](https://arxiv.org/abs/2604.16790) examines judging bias. They motivate treating peer output as evidence to assess, not authority.
- [T2J-BENCH](https://arxiv.org/abs/2605.29054) evaluates repository migrations against execution-grounded behavior, supporting observable checks over self-reported completion.
- [Superpowers releases](https://github.com/obra/superpowers/releases) and Jesse Vincent's [Superpowers 2](https://blog.fsck.com/2025/10/12/superpowers-20-came-out-yesterday-and-might-already-be-obsolete/), [Superpowers 4](https://blog.fsck.com/2025/12/18/superpowers-4/), [Superpowers 5](https://blog.fsck.com/2026/03/09/superpowers-5/), and [Superpowers 5.1](https://blog.fsck.com/2026/05/04/superpowers-5.1/) posts track upstream changes; upstream wording is not authoritative here.

## Creating a new agent or single-file skill

Add ONE file — `source/<name>.md` — and apply it the same way as an edit (below).
Never hand-edit anything under `generated/`; it is rebuilt from source every run.

`<name>` (letters, numbers, hyphens) becomes the agent/skill name. The file is
opencode-flavored: YAML frontmatter + a markdown body that IS the agent's prompt.

| Frontmatter   | Values                                       | Notes                                                              |
| ------------- | -------------------------------------------- | ------------------------------------------------------------------ |
| `description` | string                                       | Start with "Use when…" — it's what each tool reads to decide when to pick this. |
| `mode`        | `subagent` (default) \| `primary` \| `all`   | **`primary` is the one that also produces a Skill** (see below).   |
| `permission`  | `edit`/`bash`/`webfetch`: `allow`\|`ask`\|`deny` | `bash` may instead be a map with a `"*"` default + per-command overrides; `task` gates subagent spawning (opencode-only). A `deny` becomes a real restriction in every tool — see *What gets translated*. |

**Skill vs. subagent — the choice that trips people up:**

- `mode: subagent` → installed only as a **subagent**: invoked by another agent via
  the Task/Agent tool, runs in its own context, can't pause to ask the user. Use for
  delegated, self-contained jobs (a reviewer, an implementer).
- `mode: primary` → ALSO rendered as a **Skill** for Claude Code + Codex. A skill
  runs in the **main thread**, so you invoke it directly (`/<name>`) and it can pause
  for clarifying questions / sign-off while still delegating to subagents. **Want a
  `/slash` skill you drive in a workflow? set `mode: primary`.** (Mechanics: *What gets translated*.)

Minimal skill template:

~~~md
---
description: Use when <triggering situation> — <symptoms / context>.
mode: primary
permission:
  bash: allow
  edit: deny       # read-only analyst; set allow for an agent that writes code
  webfetch: deny
---

# <Title>

<The prompt: the method to follow and the output to produce, written as
instructions to the agent.>
~~~

Then apply as below and confirm the variants landed under `generated/` and the
symlink appeared in `~/.claude/skills/<name>/` (and `~/.codex/skills/<name>/`).

## Editing an agent

1. Edit `source/<name>.md`.
2. From `~/configs`, run:
   ```sh
   ansible-playbook ansible/site.yml -l <host> --tags coding_agents
   ```
3. Test in your tool.

Claude plugin skills are disabled; do not copy from the plugin cache.

The Ansible task runs `build.py`, then symlinks every variant into the right
global directory (`~/.config/opencode/agents/`, `~/.claude/agents/`,
`~/.codex/agents/`, `~/.copilot/agents/`, plus `~/.claude/skills/` and
`~/.codex/skills/` for `mode: primary` agents).

## What gets translated

`build.py` reads the opencode-flavored frontmatter and emits per-tool files.
Permission semantics are the part that actually needs translation:

| opencode source             | Claude Code (`tools:`)            | Codex (`sandbox_mode`) | Copilot (`tools:`)        |
| --------------------------- | --------------------------------- | ---------------------- | ------------------------- |
| `edit: deny`                | drops Edit / Write / NotebookEdit | `read-only`            | drops `edit`              |
| `bash: deny`                | drops Bash                        | (n/a)                  | drops `execute`           |
| `webfetch: deny`            | drops WebFetch / WebSearch        | (n/a)                  | (n/a)                     |
| all `allow` (default)       | omit `tools:` → inherit           | omit → inherit         | omit `tools:` → inherit   |

`task:` (opencode's subagent-delegation control) has no clean cross-tool
analog and is left untranslated.

**Only `deny` survives translation as a restriction.** `ask` is opencode-only and silently degrades to
*allow* in Claude/Copilot/Pi, and per-command `bash` overrides collapse to the
`"*"` default everywhere but opencode — don't rely on either as a safety gate
outside opencode. `build.py` prints a `warn` line for both cases, and for any
frontmatter key it doesn't translate.

`mode: primary` / `mode: all` agents get installed everywhere as subagents
even though they were authored as opencode primary modes. They're still
invokable in the other tools; just don't expect them to behave as a "main mode".

`mode: primary` agents additionally get rendered as a **Skill**
(`generated/{claude,codex}/skills/<name>/SKILL.md`, same content for both —
Claude Code and Codex CLI share the SKILL.md format) and symlinked to
`~/.claude/skills/<name>/` and `~/.codex/skills/<name>/`. Unlike a subagent, a
skill runs in the main thread, so it can pause for interactive checkpoints
(plan sign-off, clarifying questions) while still delegating to specialist
subagents via the Agent/Task tool — this is how `ic` becomes usable as a
"baseline" workflow in tools that have no primary-mode concept. OpenCode needs
no skill (native primary mode); Copilot has no skill output yet.

## Removing an agent

Delete `source/<name>.md`. The matching symlinks in `~/.config/opencode/agents/`,
`~/.claude/agents/`, etc. won't be auto-removed — delete them by hand.
