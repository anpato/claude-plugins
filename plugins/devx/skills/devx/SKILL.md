---
name: devx
description: >-
  Developer experience and platform engineering for the current repo: where engineers and their agents lose
  time (setup, run, test, typecheck, commit, CI) and tokens (cost per feature, what fills the context), what
  each hook costs, and fixes with before/after numbers. Use when the user asks why local dev or commits are
  slow or broken, what to fix in the dev workflow, to benchmark a workflow, what a feature costs in tokens or
  how to cut it, whether a hook or guard is worth its cost, for CI stats, which process holds a port, or
  whether the repo's Claude setup (agents, hooks, MCP, skills, CLAUDE.md) is healthy.
allowed-tools: Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/devx.py *)
argument-hint: "[survey | fix <thing> | friction | tokens | bench | env | ports | ai | ci]"
---

# devx

User arguments: `$ARGUMENTS`

The facts come from `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/devx.py <command>`. Add `--repo <path>` for
another repo, `--json` for detail, and `--help` on any command. The method (grounding, survey and fix, the
fix ladder, approvals, the report) is in `${CLAUDE_PLUGIN_ROOT}/agents/devx.md`. Follow it whichever way the
work runs.

## Route by the argument

- **A fact command** (`friction`, `tokens`, `bench …`, `env`, `ports`, `ai`, `ci`): run it inline and answer from its
  output. Lead with what matters: a signal that fired, a hook that costs or blocks, a mismatch, an orphan.
  Cite the line, and name the fix it points to.
- **`survey`**, or "where are we losing time", "what should we fix": it's read-heavy, so delegate it to the
  `devx:devx` agent with the repo path. Relay its ranked list. If the user approves some or all of it, send
  the approval to the same agent with SendMessage so it makes the fixes with its context intact. A survey
  meant for others (a team, a lead) is finished work: publish it as a page when that's available and give
  the link.
- **`fix <thing>`**: follow `agents/devx.md` inline, or delegate the baseline and proposal to `devx:devx`,
  put the proposal to the user, and send the approval back with SendMessage.
- **No argument**: run `friction`, `tokens` and `ai` inline, give the top two or three things worth fixing, and offer
  a survey.

Keep the two scopes apart. **Repo** findings are shared setup anyone who clones the repo hits. **Your
setup** findings are this engineer's machine, personal config or local state (tagged `[repo]` /
`[your setup]` in `check`, grouped in `ai`, marked in `env`; everything in `ports` is personal). A report for
others holds only repo findings.

Approval is per list: propose the fixes, then make the approved set on a branch. Commit, push, PR, stopping
a process the session didn't start, and anything outside the repo each need their own yes.
