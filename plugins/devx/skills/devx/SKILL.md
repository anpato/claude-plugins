---
name: devx
description: >-
  Developer experience and platform engineering for the current repo: where engineers and their agents lose
  time (setup, run, test, typecheck, commit, CI, review), measured baselines and targets, and fixes for a
  broken local environment or agent setup. Use when the user asks why local dev is slow or broken, what to
  improve in the dev workflow, to benchmark a workflow, for CI or PR flow stats, which process holds a port,
  whether the repo's Claude setup (agents, hooks, MCP, skills, CLAUDE.md) is healthy, or how effective
  its AI agent sessions are (output, errors, context limits, cost per PR).
allowed-tools: Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/devx.py *)
argument-hint: "[survey | improve <workflow> | fix <symptom> | env | ports | ai | friction | agents | bench | ci | pr | score]"
---

# devx

User arguments: `$ARGUMENTS`

The facts come from `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/devx.py <command>` (add `--repo <path>` for
another repo, `--json` for detail; `--help` on any command). The method — grounding in the workspace layer,
survey / improve / fix, sizing, the report format, guardrails — is in
`${CLAUDE_PLUGIN_ROOT}/agents/devx.md`. Follow it whichever way the work runs.

## Route by the argument

- **A fact command** (`env`, `ports`, `ai`, `friction`, `agents`, `bench …`, `ci`, `pr`, `score`): run it inline and
  answer from its output. Lead with what matters (a mismatch, an orphan, a dead agent, the top time sink),
  cite the line it came from, and offer the next step.
- **`survey`**, or a question like "where are we losing time", "what should we fix in our dev workflow": it's
  read-heavy and changes nothing, so delegate it to the `devx:devx` agent with the repo path and the mode.
  Relay its report. A survey meant for others (a team, a lead) is finished work: publish it as a page when
  that's available and give the link.
- **`improve <workflow>`** or **`fix <symptom>`**: these need the user's approval before a change. Either
  follow `agents/devx.md` inline, or delegate the baseline and proposal to `devx:devx`, put its proposal to
  the user, and send the approval to the same agent with SendMessage so it keeps its context.
- **No argument**: run `env` and `ai` inline, give a short health summary, and offer a survey.

Keep the two scopes apart in every answer. **Repo** findings are shared setup anyone who clones it hits;
**your setup** findings are this engineer's machine, personal config or local state (`[repo]` / `[your setup]`
in `check`, grouped in `ai`, marked in `env`; `ports` is all personal). A survey's shareable report holds only
repo findings; the engineer's own list goes to them separately.

Ask before any change, name what and where. Never stop a process the session didn't start.
