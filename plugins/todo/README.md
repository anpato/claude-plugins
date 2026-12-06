# todo

A Claude Code mod: a live pane of the tasks in progress, built like `squad`.

It shows three things:

- **In progress**: every task being worked on right now, Claude's and yours, with who is on it
  and for how long.
- **Claude's lists**: the plan Claude keeps for the current work, and one list for each subagent,
  titled with its task. A subagent's list is marked `ended` when the subagent finishes.
- **Your tasks**: a list of your own for this project, kept between sessions.

A one-line band above the prompt shows how many tasks are in progress and what the first one is.

## How Claude's tasks get there

The mod gives Claude a `todos` tool (`mcp__todo__todos`). Claude sends its whole list each time,
the way the built-in `TodoWrite` works. The tool's description asks Claude to use it only for work
with 3 or more steps. If Claude uses the
built-in `TodoWrite`, `TaskCreate` or `TaskUpdate`, the pane shows those too. Those tools still
run as usual.

Lists Claude writes live for the session. A list with nothing in progress is removed an hour after
its last change.

## Your tasks

Kept per project (the session's root folder) in the plugin's store, so every session in that
project sees the same list. The pane re-reads the store every 5 seconds and just before each
change, so a change made in another window isn't lost.

In the pane, type in the field and press Enter to add a task. Press a task to move it from to do,
to in progress, to done. Press `×` to remove it.

| Command | Does |
|---|---|
| `/todo` | open the pane |
| `/todo close` | close it |
| `/todo add <task>` | add a task |
| `/todo start <n>` | mark task `n` in progress |
| `/todo done <n>` | mark task `n` done |
| `/todo rm <n>` | remove task `n` |
| `/todo clear` | remove every done task |

Numbers match the order in the pane: open tasks first, then done ones. `/todo` runs straight
away, even while Claude is working.

## Settings (`/config`)

- `autoOpen` (default on): open the pane the first time Claude writes a list in a session.
- `claudeTasks` (default on): give Claude the `todos` tool. Off, the pane only shows your tasks and
  the built-in task tools.

## Install

```bash
claude plugin marketplace add anpato/claude-plugins
claude plugin install todo@apato-plugins
```

Mods are an early-access Claude Code feature, and their API can change between releases.

## Develop

`claude plugin validate plugins/todo` and `claude plugin test plugins/todo`.
