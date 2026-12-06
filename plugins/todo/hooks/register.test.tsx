import { expect, mock, test } from 'claude-code/testing'

const PLUGIN = 'todo'
const TOOL = 'mcp__todo__todos'
const pane = { title: '', isFocused: false, bodyColumns: 48, placement: 'dock', scroll: { offset: 0, bodyRows: 40 }, view: {} } as const
const band = { hasSurvey: false, isWorking: true, maxRows: 4, bodyColumns: 100, scroll: { offset: 0, bodyRows: 4 }, view: {} } as const
const KEY = 'project:/repo'

type On = Parameters<typeof mock.store>[0]

// Stands in for the engine: registered before the test's first call on $.
// The store is a Map the test can write to, as another session would.
const stub = (on: On, stored: Record<string, unknown> = {}) => {
  const clock = mock.clock(on, { now: 1_000 })
  const store = new Map<string, unknown>(Object.entries(stored))
  const tools: string[] = []
  const opened: unknown[] = []
  on('store.get', (_$, e) => ({ value: store.get(e.key) }))
  on('store.set', (_$, e) => {
    store.set(e.key, e.value)
    return { value: undefined }
  })
  on('command.register', (_$, e) => ({ value: { command: e.name } }))
  on('tool.register', (_$, e) => {
    tools.push(e.name)
    return { value: { tool: `mcp__todo__${e.name}` } }
  })
  on('session.root', () => ({ value: '/repo' }))
  on('ui.panes', () => ({ value: [] }))
  on('ui.open', (_$, e) => {
    opened.push(e)
    return { value: { isPlaced: true } }
  })
  on('ui.focus', () => ({ value: {} }) as never)
  on('session.start', (_$, e) => ({ cwd: e.cwd }))
  return { clock, store, tools, opened }
}

const begin = ($: { session: { start: (e: never) => Promise<unknown> } }) =>
  $.session.start({ source: 'startup', cwd: '/repo', surface: null, isInteractive: true } as never)

// The common case: nothing else stubbed.
const start = async ($: Parameters<typeof begin>[0], on: On, stored?: Record<string, unknown>) => {
  const env = stub(on, stored)
  await begin($)
  return env
}

const todos = [
  { content: 'Read the hooks', status: 'completed' },
  { content: 'Run the tests', status: 'in_progress', activeForm: 'Running the tests' },
  { content: 'Update the README', status: 'pending' },
]

for (const surface of ['terminal', 'desktop'] as const) {
  test(`${surface}: Claude's list shows in the pane and the band`, async ($, on) => {
    const { clock, tools, opened } = await start($, on)
    expect(tools).toEqual(['todos'])

    expect(await $.tool.call({ tool: TOOL, todos } as never)).toMatchObject({ result: 'ok: 3 items' })
    // The first list opens the pane, once.
    expect(opened.length).toBe(1)
    await $.tool.call({ tool: TOOL, todos } as never)
    expect(opened.length).toBe(1)

    await clock.advance(65_000)
    const ui = await $.ui.mount({ plugin: PLUGIN, surface, component: 'Pane', requestId: 'todo', props: pane })
    expect(await ui.find({ text: /In progress · 1/ })).toBeDefined()
    expect(await ui.find({ text: /Running the tests/ })).toBeDefined()
    expect(await ui.find({ text: /Claude · 1:05/ })).toBeDefined()
    expect(await ui.find({ text: /Claude · 1\/3/ })).toBeDefined()
    await ui.unmount()

    const bar = await $.ui.mount({ plugin: PLUGIN, surface, component: 'AbovePrompt', props: band })
    expect(await bar.find({ text: /todo · 1 in progress · 1 to do/ })).toBeDefined()
    await bar.unmount()
  })
}

test('nothing in progress leaves the band to the engine', async ($, on) => {
  stub(on)
  on('ui.render', ($, e) => {
    const { Text } = $.ui.resolve(e)
    return <Text>engine</Text>
  })
  await begin($)
  await $.tool.call({ tool: TOOL, todos: [{ content: 'Plan', status: 'pending' }] } as never)
  const bar = await $.ui.mount({ plugin: PLUGIN, surface: 'terminal', component: 'AbovePrompt', props: band })
  expect(await bar.find({ text: /todo ·/ })).toBeUndefined()
  await bar.unmount()
})

test('a bad todos call is answered with what to send', async ($, on) => {
  await start($, on)
  expect(await $.tool.call({ tool: TOOL, todos: 'nope' } as never)).toMatchObject({
    result: 'error: send `todos` as a list of { content, status, activeForm }',
  })
})

test("a subagent's list is titled by its task and stops counting when it ends", async ($, on) => {
  stub(on)
  on('agent.spawn', () => ({ model: 'claude-sonnet-5-5', agentId: 'a1' }))
  on('turn.complete', () => ({ text: '' }))
  await begin($)
  await $.agent.spawn({
    tool_use_id: 't1', prompt: 'p', description: 'Find the bug', subagentType: 'general-purpose',
    provider: { plugin: 'engine', tier: 'core' }, parentModel: 'claude-opus-5-5', background: false, fork: false,
  } as never)
  await $.tool.call({ tool: TOOL, agentId: 'a1', todos } as never)

  const ui = await $.ui.mount({ plugin: PLUGIN, surface: 'terminal', component: 'Pane', requestId: 'todo', props: pane })
  expect(await ui.find({ text: /Find the bug · 1\/3/ })).toBeDefined()
  expect(await ui.find({ text: /In progress · 1/ })).toBeDefined()

  await $.turn.complete({ turnId: 'u1', reason: 'answer', answer: '', agentId: 'a1' } as never)
  expect(await ui.find({ text: /In progress · 0/ })).toBeDefined()
  expect(await ui.find({ text: /ended/ })).toBeDefined()
  await ui.unmount()
})

test('TodoWrite, TaskCreate and TaskUpdate are mirrored, and still run', async ($, on) => {
  stub(on)
  const ran: string[] = []
  on('tool.call', (_$, e) => {
    ran.push(e.tool)
    if (e.tool === 'TaskCreate') return { result: { task: { id: '4', subject: 'Ship it' } } } as never
    return { result: { success: true } } as never
  })
  await begin($)
  await $.tool.call({ tool: 'TodoWrite', todos } as never)
  await $.tool.call({ tool: 'TaskCreate', agentId: 'a9', subject: 'Ship it', description: 'd', activeForm: 'Shipping it' } as never)
  await $.tool.call({ tool: 'TaskUpdate', agentId: 'a9', taskId: '4', status: 'in_progress' } as never)
  expect(ran).toEqual(['TodoWrite', 'TaskCreate', 'TaskUpdate'])

  const ui = await $.ui.mount({ plugin: PLUGIN, surface: 'terminal', component: 'Pane', requestId: 'todo', props: pane })
  expect(await ui.find({ text: /In progress · 2/ })).toBeDefined()
  expect(await ui.find({ text: /Shipping it/ })).toBeDefined()
  // a9 was never spawned through the panel, so its list has the fallback title.
  expect(await ui.find({ text: /Subagent · 0\/1/ })).toBeDefined()
  await ui.unmount()
})

test('a refused built-in call changes nothing in the pane', async ($, on) => {
  stub(on)
  on('tool.call', () => ({ deny: 'no' }))
  await begin($)
  expect(await $.tool.call({ tool: 'TodoWrite', todos } as never)).toMatchObject({ deny: 'no' })
  const ui = await $.ui.mount({ plugin: PLUGIN, surface: 'terminal', component: 'Pane', requestId: 'todo', props: pane })
  expect(await ui.find({ text: /Claude ·/ })).toBeUndefined()
  await ui.unmount()
})

test('your tasks are added, cycled, removed and kept in the store for this project', async ($, on) => {
  const { store } = await start($, on, { 'project:/other': [{ id: 'x', content: 'Other repo task', status: 'pending', createdAt: 0 }] })

  expect(await $.command.run({ command: 'todo', args: 'add Write release notes' } as never)).toMatchObject({ text: 'Added: Write release notes' })
  const ui = await $.ui.mount({ plugin: PLUGIN, surface: 'terminal', component: 'Pane', requestId: 'todo', props: pane })
  await $.ui.input({ plugin: PLUGIN, key: 'add-0', text: 'Book the demo' })
  // The field is drawn fresh for the next task.
  expect(await ui.find({ key: 'add-1' })).toBeDefined()
  expect(await ui.find({ text: /Your tasks · 2 open/ })).toBeDefined()
  expect(await ui.find({ text: /Other repo task/ })).toBeUndefined()

  const stored = store.get(KEY) as { id: string; content: string; status: string }[]
  expect(stored.map(t => t.content)).toEqual(['Write release notes', 'Book the demo'])

  // Pressing a task starts it; it counts as in progress and shows in the band.
  await ui.press({ key: `mine-${stored[0]!.id}` })
  expect(await ui.find({ text: /In progress · 1/ })).toBeDefined()
  expect((store.get(KEY) as { status: string }[])[0]?.status).toBe('in_progress')

  expect(await $.command.run({ command: 'todo', args: 'done 1' } as never)).toMatchObject({ text: 'Done: Write release notes' })
  expect(await ui.find({ text: /Done · 1/ })).toBeDefined()
  expect(await $.command.run({ command: 'todo', args: 'clear' } as never)).toMatchObject({ text: 'Cleared 1 done task.' })

  await ui.press({ key: `rm-${stored[1]!.id}` })
  expect(store.get(KEY)).toEqual([])
  expect(await $.command.run({ command: 'todo', args: 'rm 3' } as never)).toMatchObject({ text: expect.stringMatching(/There's no task 3/) })
  await ui.unmount()
})

test('tasks stored by an earlier session load, and another session\'s add shows up', async ($, on) => {
  const { clock, store } = await start($, on, { [KEY]: [{ id: 'a', content: 'From yesterday', status: 'pending', createdAt: 0 }, { bad: true }] })
  const ui = await $.ui.mount({ plugin: PLUGIN, surface: 'terminal', component: 'Pane', requestId: 'todo', props: pane })
  expect(await ui.find({ text: /From yesterday/ })).toBeDefined()
  expect(await ui.find({ text: /Your tasks · 1 open/ })).toBeDefined()

  // Another session writes the store; the pane picks it up on its next read.
  store.set(KEY, [
    { id: 'a', content: 'From yesterday', status: 'pending', createdAt: 0 },
    { id: 'b', content: 'From the other window', status: 'pending', createdAt: 1 },
  ])
  await clock.advance(5_000)
  expect(await ui.find({ text: /From the other window/ })).toBeDefined()
  await ui.unmount()
})

test('claudeTasks off registers no tool, but mirrors still work', { options: { claudeTasks: false } }, async ($, on) => {
  const { tools } = stub(on)
  on('tool.call', () => ({ result: {} }) as never)
  await begin($)
  expect(tools).toEqual([])
  await $.tool.call({ tool: 'TodoWrite', todos } as never)
  const ui = await $.ui.mount({ plugin: PLUGIN, surface: 'terminal', component: 'Pane', requestId: 'todo', props: pane })
  expect(await ui.find({ text: /Claude · 1\/3/ })).toBeDefined()
  await ui.unmount()
})

test('autoOpen off never opens the pane by itself', { options: { autoOpen: false } }, async ($, on) => {
  const { opened } = await start($, on)
  await $.tool.call({ tool: TOOL, todos } as never)
  expect(opened).toEqual([])
})
