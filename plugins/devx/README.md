# devx

A developer-experience and platform engineer for any repo. It finds where engineers and their agents lose
time in the daily order of operations (setup → run → test → commit → PR → CI → merge). It measures that,
ranks the opportunities by engineer-hours returned, lands fixes after you approve them, and re-measures. It
also fixes broken local environments and agent setups. At session start it checks each repo's agent setup
and says what's missing.

## Install

```
/plugin install devx --marketplace anpato/claude-plugins
```

Or, with the marketplace already added: `command claude plugin install devx@apato-plugins`.

## Pieces

| Piece | What it does |
|---|---|
| `devx` agent (`agents/devx.md`) | Survey, improve or fix, at staff level: grounds itself in the repo's own workspace layer and instructions, works from evidence, sizes by reach, classes each item as a quick win or an RFC, asks before every change |
| `/devx` skill | Runs the fact commands inline; hands a survey to the agent |
| SessionStart hook | `devx.py check --hook`: up to 5 lines of context when the repo has a known gap (agents or skills that won't load, unwired or missing hooks, a duplicate MCP server, a missing per-repo plugin, a toolchain mismatch, stale deps); nothing when it's clean. No network, about 100–300 ms |
| `scripts/devx.py` | The facts. Python 3 stdlib only |

## Commands

```bash
python3 scripts/devx.py env        # workspace layer, stack, toolchain pins vs active, env keys, stale deps, docker
python3 scripts/devx.py ports      # TCP listeners, the repo or worktree each runs from, orphans
python3 scripts/devx.py ai         # agent setup audit of the repo (and ~/.claude)
python3 scripts/devx.py friction   # where agent sessions spent time: tools, workflow tags, command families
python3 scripts/devx.py agents     # agent effectiveness: PRs and commits, tool errors by cause, compactions, tokens
python3 scripts/devx.py bench commit-hook --runs 5 -- 'git hook run pre-commit'
python3 scripts/devx.py bench commit-hook --compare
python3 scripts/devx.py ci         # GitHub Actions: duration, queue, failure and rerun rates per workflow
python3 scripts/devx.py pr         # merged PRs: time to first review, review to merge, lead time, size
python3 scripts/devx.py score      # scorecard from the latest saved results
```

Every command takes `--repo <path>` and `--json`.

## What the numbers mean

- **friction** reads Claude Code transcripts (`~/.claude/projects`) for sessions in the repo and its
  worktrees. A call's wait is the time from its tool_use to its tool_result. Background calls and calls a
  person approved are left out. Bash waits are capped at the call's timeout. The auto-mode classifier's
  latency is included. It covers agent sessions, not your own terminal. Use it to pick what to measure, not
  as the baseline.
- **agents** reads the same transcripts. PRs are distinct PR links sessions recorded (linked, not necessarily
  opened there). Commits are `git commit` calls that returned without error. Tokens are de-duplicated per
  message. Cost is the API-list-price figure Claude Code records, not what a subscription bills.
- **bench** is the baseline. It records N runs with median, p90, git sha, dirty flag and machine in
  `~/.local/state/devx/<repo>/bench.jsonl`. `--compare` warns when the machine or command differs.
- **ci** and **pr** are read-only `gh` calls. PR lead time is open → merge, not commit → production.
- **score** shows a missing metric as missing; it never estimates one.

## Repo vs engineer

Every finding has a scope. **Repo**: shared setup (committed hooks, scripts, CI, `CLAUDE.md`, `.claude/`,
`.mcp.json`, the workspace layer) that anyone who clones the repo hits. **Engineer**: one person's machine,
shell and toolchain defaults, personal config (`~/.claude`, `settings.local.json`, `CLAUDE.local.md`), local
`.env` files, installs and running processes. `ai` and `check` decide by what git tracks; `env` marks the
engineer's parts; `ports` is all engineer. A survey produces a shareable report of repo findings, and a
separate list for the engineer who ran it.

## Workspace layers

If a repo has a sibling `*-base` repo with `repos.json` and `scripts/doctor.sh` that lists it (for example
sentia-base), devx treats that layer as the owner of local development. It uses the layer's scripts, and
`ports` shows which service `repos.json` expects on each port.

## Per-repo setup

The hook checks the convention in `~/.claude/rules/skills-and-plugins.md`: language plugins are enabled per
repo, not globally. Add new stack mappings to `STACK_SETUP` in `scripts/devx.py`.

## Tests

```bash
python3 -I -m unittest discover -s plugins/devx/tests
```
