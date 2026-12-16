---
name: red-team-plan
description: >-
  Hand a plan file (a Claude Code plan, a design doc, an RFC) to the crew:red-teamer agent, a
  separate Opus reviewer that doesn't share the planner's blind spots, and report the risks it finds
  before the plan is approved. Triggers on: "red-team my plan", "red-team the plan file", "review
  the plan before I approve", "check this plan file", "get a second opinion on the plan".
user-invocable: true
---

# Red-Team Plan

A plan reviewed by the session that wrote it shares that session's blind spots. This skill gets it a
review from a separate agent, `crew:red-teamer`, before it's approved, and reports only the risks that
hold up.

Use `red-team-build` instead to attack a design inline, in this conversation, without a separate agent.

## Step 1: Find the plan

Use the first that applies, and tell the user which file you picked:

1. A path the user gave.
2. The plan file this session is writing (plan mode names it in its instructions).
3. The newest file in `~/.claude/plans/`: `ls -t ~/.claude/plans/*.md | head -1`. That folder holds
   plans from every project, so show the user the file's name and first heading, and wait for them to
   confirm it before you go on.

Read the plan yourself. If it has no goal or context section, take the goal from the conversation; the
agent needs it.

## Step 2: Brief the agent

Spawn `crew:red-teamer` with this brief (fill each part; don't point at "the thing we discussed"):

- **Goal**: find the ways this plan will fail or not solve its problem, before it's approved.
- **Context**: the plan's absolute path, the repo path, the goal the plan serves in a sentence or two,
  and anything already decided that isn't up for debate (the user's choices made during planning).
- **Scope**: the plan and the code it touches. Out of scope: rewriting the plan, and style.
- **Output**: the agent's own report headings.

If `crew:red-teamer` isn't available (the `crew` plugin isn't installed), say so, and offer to run
`red-team-build` here instead, noting it will share this session's blind spots.

## Step 3: Check the findings

The agent's findings are claims. For each must-handle risk and each "claim that doesn't hold", open the
evidence it cites (`file:line`, or rerun its command) and confirm it says what the agent says. Drop what
doesn't hold up, and list each dropped finding in the report with the reason.

## Step 4: Report

Lead with the must-handle risks you confirmed, each with its failure scenario, evidence and mitigation.
Then the plan's claims that don't hold, then accept-and-monitor risks in a line each, then any findings
you dropped and why. Keep the agent's full report out of the reply unless asked.

Then offer to fold the mitigations into the plan file. Don't edit the plan until the user says yes. In
plan mode the plan file is the one file you may edit, so this works before approval.
