# Adversary

An adversarial reviewer and red-teamer for Claude Code. The default stance is to **break things**,
not bless them — hunt bugs, failure modes, and hidden assumptions instead of rubber-stamping.

## Skills

| Skill | Command | Purpose |
|-------|---------|---------|
| **Adversarial Review** | `/adversary:adversarial-review` | Attack a PR, diff, or existing code — find bugs, edge cases, and broken assumptions. |
| **Red-Team Build** | `/adversary:red-team-build` | Pre-mortem a design, plan, or feature before/while building — surface failure modes up front. |
| **Red-Team Plan** | `/adversary:red-team-plan` | Hand a plan file to the `crew:red-teamer` agent for a review that doesn't share the planner's blind spots, before you approve it. |

## How it works

1. **Adversarial Review** auto-triggers on "review my PR", "poke holes in this", "try to break
   this", "find the bugs". It reads the actual diff, enumerates the attack surface, and reports each
   finding with a concrete failure scenario — labeled **CONFIRMED** or **PLAUSIBLE**.
2. **Red-Team Build** auto-triggers on "pre-mortem", "stress-test this design", "what could break
   this", "before I build this". It writes an incident retro *from the future*, attacks the design
   across scale/concurrency/failure/security/ops dimensions, and audits load-bearing assumptions.
3. **Red-Team Plan** triggers on "red-team my plan" and "review the plan before I approve". It finds
   the plan file (the path you give, the one plan mode is writing, or the newest in
   `~/.claude/plans/`), hands it to `crew:red-teamer`, checks the evidence behind each must-handle
   risk, and offers to fold the mitigations into the plan. It needs the `crew` plugin; without it,
   it offers to run Red-Team Build inline instead.

## Philosophy

- **A failure scenario or it didn't happen.** Every finding is reproducible on paper.
- **CONFIRMED vs PLAUSIBLE, always labeled.** A guess is never laundered as a fact.
- **Steelman first, then break.** Understand the strongest case for the code, then attack it.
- **A fair adversary.** Attack the work, not the author — and end with fixes, not just doom.

## Relationship to other tools

- The built-in `/code-review` skill does the systematic mechanical sweep of a diff. **Adversarial
  Review** is the *stance* layered on top — run `/code-review` for coverage, then attack.
- **Red-Team Build** runs in your session, so it shares the blind spots of whoever wrote the plan.
  **Red-Team Plan** runs the same method in a separate agent (`crew:red-teamer`, which preloads
  Red-Team Build). Diffs get the same treatment from `crew:reviewer`, which preloads Adversarial
  Review.
- The `rubber-ducky` plugin explores a problem space openly. **Red-Team Build** attacks a *chosen*
  direction, so it comes after a direction exists.
