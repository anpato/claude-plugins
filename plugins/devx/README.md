# devx

A platform and developer-experience engineer for any repo. It finds where engineers and their agents lose
time (setup → run → test → commit → CI) and tokens (what the repo costs an agent per feature), deletes
what doesn't pay for itself, makes the rest cheaper, and proves each change with a before/after number. When a problem keeps coming back, it proposes the tool that
ends it. It also fixes broken local environments and agent setups, and at session start it says what the
repo's agent setup is missing.

## Install

```
/plugin install devx --marketplace anpato/claude-plugins
```

Or, with the marketplace already added: `command claude plugin install devx@apato-plugins`.

## Pieces

| Piece | What it does |
|---|---|
| `devx` agent (`agents/devx.md`) | Survey or fix: grounds itself in the repo's workspace layer and instructions, reads the signals, benches the top candidates, finds the mechanism, and works down a fix ladder (remove → make cheaper → self-serve tool → RFC). You approve the list once; it makes the fixes on a branch and re-measures |
| `/devx` skill | Runs the fact commands inline; hands a survey to the agent |
| SessionStart hook | `devx.py check --hook`: up to 5 lines of context when the repo has a known gap (agents or skills that won't load, unwired or missing hooks, a duplicate MCP server, a missing per-repo plugin, a toolchain mismatch, stale deps), and nothing when it's clean. No network, about 100 ms |
| `scripts/devx.py` | The facts. Python 3 stdlib only |

## Commands

```bash
python3 scripts/devx.py friction   # signals, hook cost, waits by tool / workflow tag / command family
python3 scripts/devx.py tokens     # tokens per feature, where the context goes, what the start holds, token signals
python3 scripts/devx.py bench commit-hook --runs 5 -- 'git hook run pre-commit'
python3 scripts/devx.py bench commit-hook --compare
python3 scripts/devx.py env        # workspace layer, stack, toolchain pins vs active, env keys, stale deps, docker
python3 scripts/devx.py ports      # TCP listeners, the repo or worktree each runs from, orphans (deleted dir, or a test binary whose parent exited)
python3 scripts/devx.py ai         # agent setup audit of the repo (and ~/.claude)
python3 scripts/devx.py ci         # GitHub Actions: duration, failure and rerun rates per workflow
```

Every command takes `--repo <path>` and `--json`.

## What the numbers mean

**friction** reads Claude Code transcripts (`~/.claude/projects`) for sessions in the repo and its worktrees.
It covers agent sessions, not your own terminal, so use it to pick what to measure. `bench` gives the
baseline.

Signals (thresholds in `SIGNALS` at the top of `devx.py`):

| Signal | Fires when |
|---|---|
| friction burst | 3+ hook blocks or automatic permission denials within 5 min in a session (your own rejections don't count) |
| retry loop | one command family fails 3+ times within 10 min in a session |
| slow step | a foreground unit test, typecheck, lint, build, install, commit, push or e2e call takes over 60 s |
| cold cache | turbo prints a cache hit rate under 30% |
| polling | a call sleeps, alone or in a loop: a readiness check would replace it |
| context limit | a session compacts automatically |
| marathon session | first to last activity spans over 2 h |
| tool misuse | the harness refuses a call for how it was made (unread file, wrong parameters) |
| smooth session | 20+ edits and no blocks (the good one) |

Hook cost comes from the hook records Claude Code writes: runs, total `durationMs`, p90, and blocks for each
hook, named by the script it runs. A block has no duration. Hook output and blocking messages are never
read into the report.

A compound command (`gofmt && go vet && go test`) counts under its heaviest step: e2e, then unit tests, build,
install, typecheck, lint, push, commit. With none of those, it counts under the first step.

A call's wait runs from its tool_use to its tool_result. Background calls and calls a person approved are
left out, Bash waits are capped at the call's timeout, and the auto-mode classifier's latency is included.

**tokens** reads the same transcripts for what a feature costs in tokens. A feature is a PR a session
opened (Claude Code's `pr-link` records); its cost includes the session's subagents. Nearly all of the cost
is context re-read on every call (cache reads), so it is context size × calls.

A session whose agents made more of the edits than it did is a **coordinator**: it briefed, reviewed and
integrated their work. Its cost per PR is split into coordinating (the main session) and the agents' work.
A session that made most edits itself did the work, even if agents explored or reviewed for it.

- Context tokens are input + cache read + cache write of every API call. Usage is counted once per message
  (Claude Code writes a record per content block).
- Each call's growth over the previous call is exact. It is split into what came in between: the previous
  call's output, including thinking (from usage), tool results, prompts and injected skill text
  (characters / 4). What's left is the harness's own additions (reminders, attachments). On local-stack,
  growth matched output + results at a median ratio of 1.02, and 1.05 with thinking included.
- Carried tokens are each addition × the calls that re-read it before the next compaction, so the carried
  total equals the context actually sent. After a compaction, up to the session's first context counts as
  the starting context and the rest as the compaction summary.
- File reads (`Read`, `sed -n`, `cat`, `head`, `tail`) are grouped by repo path, with worktrees folded
  into the main path. Paths outside the repo are never shown.

Token signals (thresholds in `TOKEN_SIGNALS`):

| Signal | Fires when |
|---|---|
| heavy output | one tool result is over 10k tokens |
| re-reads | a session reads the same repo file 3+ times |
| big start | a session's first call carries over 40k tokens |
| long instructions | the repo's always-loaded instruction files are over 4k tokens |
| long session | a session that did the work itself took over 300 calls or 2+ compactions for one feature |
| heavy coordination | a coordinator's own context is over 50% of its session's: coordinating cost more than the work |
| inline scripts | agents wrote 20+ inline scripts (`python3 -`, heredocs, `bash -c`) |

**bench** records N runs with median, p90, output size (≈ tokens for an agent that reads it), git sha, dirty flag and machine in
`~/.local/state/devx/<repo>/bench.jsonl`. `--compare` warns when the machine or command differs.

**ci** makes read-only `gh` calls. Durations over 6 h are last-updated artifacts and are left out. GitHub's
run data has no queue time.

## Repo vs engineer

Every finding has a scope. **Repo** means shared setup (committed hooks, scripts, CI, `CLAUDE.md`,
`.claude/`, `.mcp.json`, the workspace layer) that anyone who clones the repo hits. **Engineer** means one
person's machine, shell and toolchain defaults, personal config (`~/.claude`, `settings.local.json`,
`CLAUDE.local.md`), local `.env` files, installs and running processes. `ai` and `check` decide by what git
tracks, `env` marks the engineer's parts, and everything in `ports` is the engineer's. A survey gives a report of repo findings,
plus a separate list for the engineer who ran it.

## Workspace layers

If a repo has a sibling `*-base` repo with `repos.json` and a `scripts/doctor.sh` that lists the repo, devx
treats that layer as the owner of local development. It uses the layer's scripts, and `ports` shows which
service `repos.json` expects on each port.

## Per-repo setup

The hook checks the convention in `~/.claude/rules/skills-and-plugins.md`: language plugins are enabled per
repo, not globally. Add new stack mappings to `STACK_SETUP` in `scripts/devx.py`.

## Tests

```bash
python3 -I -m unittest discover -s plugins/devx/tests
```
