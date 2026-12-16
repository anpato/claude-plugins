# crew

Six subagents to use instead of `general-purpose`. Each one has its checks and report format built in,
so a brief only has to say what to do, not how to do it well.

## Install

```
/plugin install crew --marketplace anpato/claude-plugins
```

Or, with the marketplace already added: `command claude plugin install crew@apato-plugins`.

## Agents

| Agent | Model | Use it for | It won't |
|---|---|---|---|
| `crew:builder` | default (Sonnet) | Building or fixing from a written brief | Report a check it didn't run, or a screenshot it didn't open |
| `crew:reviewer` | Opus | Reviewing a diff or a builder's work against its brief or findings | Edit the code under review |
| `crew:ui-tester` | default (Sonnet) | Playtests, UI sweeps, screenshot parity: using the running app like a real person | Fix code |
| `crew:red-teamer` | Opus | Attacking a plan or design before it's built, with eyes the planner doesn't share | Edit the plan or the code |
| `crew:copy-reviewer` | Opus | Reviewing user-facing strings for facts, consistency and voice | Edit files |
| `crew:judge` | Opus | Blind A/B comparisons against a rubric. Run it twice with the order swapped | Guess which candidate is new |

Skills preloaded from elsewhere (they must be installed on the machine):

| Agent | Skill | Where it lives |
|---|---|---|
| builder | `human-product-copy` | `~/.claude/skills` |
| reviewer | `adversary:adversarial-review` | the `adversary` plugin |
| red-teamer | `adversary:red-team-build` | the `adversary` plugin |
| ui-tester | `ux-review` | `~/.claude/skills` |
| copy-reviewer | `human-product-copy` | `~/.claude/skills` |

A plugin agent can preload skills from outside its own plugin. This was checked on 2026-12-09 with a
probe agent that quoted each skill's first heading and sentence, and both matched the files. The
red-teamer's `red-team-build` was checked the same way on 2026-12-16, and matched too.

## Briefs

Each agent's `description` says what its brief needs. In short:

- **builder:** the goal, the worktree, the files and conventions that matter, a "Done means" list, a
  `TEST_PORT_OFFSET` when agents run in parallel, and what's out of scope.
- **reviewer:** the diff range or worktree, the brief or findings, and the builder's report.
- **red-teamer:** the plan's file path, the repo, the goal the plan serves, and what's out of scope.
- **ui-tester:** how to reach the app, the screens and flows in scope, the design to compare against,
  and the widths.
- **copy-reviewer:** the diff, files or design file, plus the product and its audience.
- **judge:** candidates labelled only A and B, and the rubric.

When a workflow passes a schema, the agents fill it instead of their default report headings.

## Why these six

They come from an analysis of 279 subagent runs and 985 user messages across 80 projects (2026-12-09).
Roles that briefs and workflow prompts kept retyping, and the failures behind them:

- **builder:** about 40 build briefs repeated the same boilerplate. Builders ran their tests (69 of 80),
  but some skipped their own screenshots, used substitutes for assets that were already on disk, left
  half-finished files that broke other agents' lint, and left servers holding ports.
- **reviewer:** more than 25 Opus review and verify passes, each with the same skeptic prompt pasted in.
- **ui-tester:** the most common complaints were "you didn't actually test it", "did you check your
  work?" and screens that didn't match the brief.
- **copy-reviewer:** 7 Opus copy passes in workflows, and repeated complaints about AI-sounding copy.
- **judge:** blind A/B judging, run in both orders, kept being written out by hand.
- **red-teamer** (added 2026-12-16): `red-team-build` had been used 9 times, and a skill runs in the
  session that calls it, usually the one that wrote the plan, so the review shares the planner's blind
  spots. Diffs already had `reviewer` for a separate review; plans had nothing.
