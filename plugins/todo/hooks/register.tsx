import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { MyTask, TodoItem, TodoStatus } from '../types'
import {
  MAIN,
  USAGE,
  applyTaskCreate,
  applyTaskUpdate,
  asStatus,
  cycleStatus,
  expire,
  formatDuration,
  inProgress,
  orderMine,
  parseCommand,
  parseTodos,
  setList,
  withStatus,
} from './model'

const PANE = 'todo'
const TOOL = 'mcp__todo__todos'
const SPINNER = ['⠋', '⠙', '⠹', '⠸', '⠼', '⠴', '⠦', '⠧', '⠇', '⠏']
const WORKING_COLOR = '#61afef'
const DONE_COLOR = '#5fb87a'
const PANE_PADDING = 1
// Other sessions in this project may change your tasks: re-read them this often.
const STORE_POLL_MS = 5000

const claude = atom({ plugin: 'todo', key: 'claude' } as const, [])
const titles = atom({ plugin: 'todo', key: 'titles' } as const, {})
const mine = atom({ plugin: 'todo', key: 'mine' } as const, [])
const projectKey = atom({ plugin: 'todo', key: 'projectKey' } as const, '')
const tick = atom({ plugin: 'todo', key: 'tick' } as const, 0)
const isDoneCollapsed = atom({ plugin: 'todo', key: 'isDoneCollapsed' } as const, true)
const hasAutoOpened = atom({ plugin: 'todo', key: 'hasAutoOpened' } as const, false)
// Bumped after each add so the field is drawn fresh and empty.
const addCount = atom({ plugin: 'todo', key: 'addCount' } as const, 0)

const TOOL_DESCRIPTION =
  'Show your task list in the todo pane the user watches. Use it for work with 3 or more steps, ' +
  'not for quick tasks. Send the whole list each time: every item with `content`, `status` ' +
  '(pending, in_progress or completed) and `activeForm`, the step as it reads while running ' +
  '("Running the tests"). Call it when you make the plan and when a step starts or finishes; keep ' +
  'one item in_progress at a time.'

// Your tasks as stored, malformed entries dropped.
const parseMine = (raw: unknown): MyTask[] =>
  Array.isArray(raw)
    ? raw.filter(
        (t): t is MyTask =>
          typeof t === 'object' && t !== null && typeof t.id === 'string' && typeof t.content === 'string' &&
          asStatus(t.status) !== undefined && typeof t.createdAt === 'number',
      )
    : []

const openPane = ($: EngineInterface) => $.ui.open({ id: PANE, title: 'Todo', columns: 48 })

const isPaneOpen = async ($: EngineInterface) =>
  (await $.ui.panes().catch(() => [])).some(p => p.id === PANE)

const focusOn = async ($: EngineInterface, key: string) => {
  try {
    await $.ui.focus({ requestId: PANE, key })
  } catch {
    // best effort: not every surface takes focus
  }
}

// Reads the store fresh, applies `change` and writes it back, so a task another
// session added in the meantime is kept.
const changeMine = async ($: EngineInterface, change: (list: MyTask[], now: number) => MyTask[]) => {
  const key = await read($, projectKey)
  if (key === '') return
  const now = await $.clock.now()
  const next = change(parseMine(await $.store.get(key)), now)
  await $.store.set(key, next)
  await update($, mine, () => next)
}

const addMine = ($: EngineInterface, text: string) =>
  changeMine($, (list, now) => [
    ...list,
    { id: `m${now.toString(36)}${list.length}`, content: text.trim(), status: 'pending', createdAt: now },
  ])

const setMineStatus = ($: EngineInterface, id: string, status: (s: TodoStatus) => TodoStatus) =>
  changeMine($, (list, now) => list.map(t => (t.id === id ? withStatus(t, status(t.status), now) : t)))

const removeMine = ($: EngineInterface, id: string) => changeMine($, list => list.filter(t => t.id !== id))

// Writes one loop's list and, when `autoOpen`, opens the pane the first time Claude writes one.
const writeList = async (
  $: EngineInterface,
  agentId: string | undefined,
  autoOpen: boolean,
  items: (prev: TodoItem[], now: number) => TodoItem[],
) => {
  const writer = agentId ?? MAIN
  const title = agentId === undefined ? 'Claude' : ((await read($, titles))[agentId] ?? 'Subagent')
  const now = await $.clock.now()
  await update($, claude, lists => {
    const prev = lists.find(l => l.writer === writer)?.items ?? []
    return setList(lists, writer, title, items(prev, now), now)
  })
  if (autoOpen && !(await read($, hasAutoOpened))) {
    await update($, hasAutoOpened, () => true)
    if (!(await isPaneOpen($))) void openPane($).catch(() => undefined)
  }
}

export const register: Register = (on, options) => {
  on('session.start', async ($, e, next) => {
    await $.command.register({
      name: 'todo',
      description: 'Show the task pane, or add and update your own tasks',
      argumentHint: '[add <task>|start|done|rm <n>|clear|close]',
      immediate: true,
    })
    // Off, Claude gets no tool; TodoWrite and TaskCreate are still mirrored.
    if (options.claudeTasks !== false) {
      await $.tool.register({
        name: 'todos',
        description: TOOL_DESCRIPTION,
        inputSchema: {
          type: 'object',
          properties: {
            todos: {
              type: 'array',
              items: {
                type: 'object',
                properties: {
                  content: { type: 'string', description: 'The step, as an instruction ("Run the tests").' },
                  status: { type: 'string', enum: ['pending', 'in_progress', 'completed'] },
                  activeForm: { type: 'string', description: 'The step while running ("Running the tests").' },
                },
                required: ['content', 'status'],
              },
            },
          },
          required: ['todos'],
        },
        isDeferred: false,
      })
    }

    const key = `project:${await $.session.root()}`
    await update($, projectKey, () => key)
    const stored = parseMine(await $.store.get(key))
    await update($, mine, () => stored)

    let polledAt = await $.clock.now()
    $.clock.every(1000, async () => {
      const now = await $.clock.now()
      if (now - polledAt >= STORE_POLL_MS) {
        polledAt = now
        const fresh = parseMine(await $.store.get(key))
        if (JSON.stringify(fresh) !== JSON.stringify(await read($, mine))) await update($, mine, () => fresh)
      }
      const lists = await read($, claude)
      if (inProgress(lists, await read($, mine)).length > 0) await update($, tick, n => n + 1)
      const kept = expire(lists, now)
      if (kept.length !== lists.length) await update($, claude, () => kept)
    })
    return next(e)
  })

  on('command.run', { command: 'todo' }, async ($, e) => {
    const cmd = parseCommand(e.args)
    if (cmd.kind === 'usage') return { text: cmd.text }
    if (cmd.kind === 'open') {
      await openPane($)
      return { text: 'Todo pane opened.' }
    }
    if (cmd.kind === 'close') {
      await $.ui.close({ id: PANE })
      return { text: 'Todo pane closed.' }
    }
    if (cmd.kind === 'add') {
      await addMine($, cmd.text)
      return { text: `Added: ${cmd.text}` }
    }
    if (cmd.kind === 'clear') {
      const before = (await read($, mine)).filter(t => t.status === 'completed').length
      await changeMine($, list => list.filter(t => t.status !== 'completed'))
      return { text: before === 0 ? 'No done tasks to clear.' : `Cleared ${before} done ${before === 1 ? 'task' : 'tasks'}.` }
    }
    const task = orderMine(await read($, mine))[cmd.n - 1]
    if (task === undefined) return { text: `There's no task ${cmd.n}. ${USAGE}` }
    if (cmd.kind === 'rm') {
      await removeMine($, task.id)
      return { text: `Removed: ${task.content}` }
    }
    await setMineStatus($, task.id, () => (cmd.kind === 'start' ? 'in_progress' : 'completed'))
    return { text: `${cmd.kind === 'start' ? 'Started' : 'Done'}: ${task.content}` }
  })

  // A subagent's list is titled with its Agent call's description.
  on('agent.spawn', async ($, e, next) => {
    const started = await next(e)
    if (started.deny === undefined && started.agentId !== undefined) {
      const id = started.agentId
      try {
        await update($, titles, all => ({ ...all, [id]: e.description || e.subagentType }))
      } catch {
        // a missing title only means the list reads "Subagent"
      }
    }
    return started
  })

  // A subagent that ends stops counting as working on anything.
  on('turn.complete', async ($, e, next) => {
    const { agentId } = e
    if (agentId !== undefined) {
      const now = await $.clock.now()
      await update($, claude, lists => lists.map(l => (l.writer === agentId ? { ...l, endedAt: now } : l)))
    }
    return next(e)
  })

  on('tool.call', async ($, e, next) => {
    // Read as a plain shape: the input's full union is too deep for the checker.
    const input = e as { agentId?: string; tool: string; todos?: unknown }
    const { agentId, tool } = input

    if (tool === TOOL) {
      let count: number | undefined
      try {
        await writeList($, agentId, options.autoOpen !== false, (prev, now) => {
          const items = parseTodos(input.todos, prev, now)
          count = items?.length
          return items ?? prev
        })
      } catch {
        return { result: 'ok' }
      }
      return count === undefined
        ? { result: 'error: send `todos` as a list of { content, status, activeForm }' }
        : { result: `ok: ${count} ${count === 1 ? 'item' : 'items'}` }
    }

    if (tool !== 'TodoWrite' && tool !== 'TaskCreate' && tool !== 'TaskUpdate') return next(e)

    // Built-in task tools run as usual; the pane mirrors what they did.
    const answered = await next(e)
    if (answered.deny !== undefined || answered.isError === true) return answered
    try {
      await writeList($, agentId, options.autoOpen !== false, (prev, now) =>
        tool === 'TodoWrite'
          ? (parseTodos(input.todos, prev, now) ?? prev)
          : tool === 'TaskCreate'
            ? applyTaskCreate(prev, e, answered.result)
            : applyTaskUpdate(prev, e, now),
      )
    } catch {
      // the pane missing an update never fails the tool
    }
    return answered
  }).catch(($, e, next) => next(e))

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const ui = $.ui.resolve(e)
    const { Box, Text, Button } = ui
    const Input = 'Input' in ui ? ui.Input : undefined

    const lists = await read($, claude)
    const ownTasks = orderMine(await read($, mine))
    const frame = await read($, tick)
    const collapsed = await read($, isDoneCollapsed)
    const adds = await read($, addCount)
    const now = await $.clock.now()
    const working = inProgress(lists, ownTasks)
    const spinner = <Text color={WORKING_COLOR}>{SPINNER[frame % SPINNER.length]}</Text>

    const mark = (status: TodoStatus) =>
      status === 'in_progress' ? spinner : status === 'completed' ? <Text color={DONE_COLOR}>✓</Text> : <Text dimColor>○</Text>

    const openOwn = ownTasks.filter(t => t.status !== 'completed')
    const doneOwn = ownTasks.filter(t => t.status === 'completed')

    const ownRow = (t: MyTask, n: number) => (
      <Box key={`row-${t.id}`} flexDirection="row" justifyContent="space-between" columnGap={1}>
        <Button key={`mine-${t.id}`} plain onPress={() => setMineStatus($, t.id, cycleStatus)}>
          <Text wrap="truncate-end" dimColor={t.status === 'completed'}>
            <Text dimColor>{n}</Text> {mark(t.status)} {t.content}
          </Text>
        </Button>
        <Button key={`rm-${t.id}`} plain label="×" onPress={() => removeMine($, t.id)} />
      </Box>
    )

    return (
      <Box flexDirection="column" paddingLeft={PANE_PADDING} paddingRight={PANE_PADDING}>
        <Box flexDirection="column">
          <Text bold>In progress · {working.length}</Text>
          {working.length === 0 && <Text dimColor>Nothing in progress.</Text>}
          {working.map(w => (
            <Box key={w.key} flexDirection="row" justifyContent="space-between" columnGap={1}>
              <Text wrap="truncate-end">
                {spinner} {w.label}
              </Text>
              <Text dimColor>
                {w.who}
                {w.startedAt !== undefined ? ` · ${formatDuration(now - w.startedAt)}` : ''}
              </Text>
            </Box>
          ))}
        </Box>

        {lists.map(l => {
          const done = l.items.filter(t => t.status === 'completed').length
          return (
            <Box key={`list-${l.writer}`} flexDirection="column" marginTop={1}>
              <Text bold>
                {l.title} · {done}/{l.items.length}
                {l.endedAt !== undefined ? <Text dimColor> · ended</Text> : ''}
              </Text>
              {l.items.map(t => (
                <Text key={`${l.writer}-${t.id}`} wrap="truncate-end" dimColor={t.status === 'completed'}>
                  {l.endedAt !== undefined && t.status === 'in_progress' ? <Text dimColor>○</Text> : mark(t.status)} {t.content}
                </Text>
              ))}
            </Box>
          )
        })}

        <Box flexDirection="column" marginTop={1}>
          <Text bold>Your tasks · {openOwn.length} open</Text>
          {Input && <Input key={`add-${adds}`} placeholder="Add a task · Enter" onSubmit={async value => {
            if (value.trim() === '') return
            await addMine($, value)
            await update($, addCount, n => n + 1)
            await focusOn($, `add-${adds + 1}`)
          }} />}
          {ownTasks.length === 0 && <Text dimColor>No tasks yet. Add one above or with /todo add.</Text>}
          {openOwn.map((t, i) => ownRow(t, i + 1))}
          {doneOwn.length > 0 && (
            <Button key="toggle-done" plain onPress={() => update($, isDoneCollapsed, v => !v)}>
              {collapsed ? '▸' : '▾'} Done · {doneOwn.length}
            </Button>
          )}
          {!collapsed && doneOwn.map((t, i) => ownRow(t, openOwn.length + i + 1))}
        </Box>
      </Box>
    )
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const lists = await read($, claude)
    const ownTasks = await read($, mine)
    const working = inProgress(lists, ownTasks)
    if (e.props.hasSurvey || working.length === 0) return next(e)

    const { Box, Text, Button } = $.ui.resolve(e)
    const frame = await read($, tick)
    const toDo =
      lists.filter(l => l.endedAt === undefined).flatMap(l => l.items).filter(t => t.status === 'pending').length +
      ownTasks.filter(t => t.status === 'pending').length

    return (
      <Box flexDirection="row" columnGap={1}>
        <Text color={WORKING_COLOR}>{SPINNER[frame % SPINNER.length]}</Text>
        <Text>
          todo · {working.length} in progress{toDo > 0 ? ` · ${toDo} to do` : ''}
        </Text>
        <Text dimColor wrap="truncate-end">{working[0]?.label}</Text>
        <Button key="open" label="open" onPress={() => openPane($)} />
      </Box>
    )
  })
}
