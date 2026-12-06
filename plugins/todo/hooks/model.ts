import type { ClaudeList, MyTask, TodoItem, TodoStatus } from '../types'

// The key of the main conversation's list; a subagent's is its agentId.
export const MAIN = 'main'

// A list with nothing in progress is dropped this long after its last write.
export const LIST_TTL_MS = 60 * 60 * 1000

const STATUSES: readonly TodoStatus[] = ['pending', 'in_progress', 'completed']

export const asStatus = (v: unknown): TodoStatus | undefined =>
  STATUSES.includes(v as TodoStatus) ? (v as TodoStatus) : undefined

const asText = (v: unknown): string | undefined =>
  typeof v === 'string' && v.trim() !== '' ? v.trim() : undefined

// Moves an item to `status`, stamping when it started and ended.
export const withStatus = <T extends TodoItem | MyTask>(item: T, status: TodoStatus, now: number): T => {
  if (item.status === status) return item
  if (status === 'in_progress') return { ...item, status, startedAt: now, endedAt: undefined }
  if (status === 'completed') return { ...item, status, endedAt: now }
  return { ...item, status, startedAt: undefined, endedAt: undefined }
}

// The whole list a TodoWrite-shaped call sends, replacing what that writer had.
// Items keep their start time when their text and status carry over.
// Malformed entries are skipped; undefined when `todos` isn't a list at all.
export const parseTodos = (raw: unknown, previous: readonly TodoItem[], now: number): TodoItem[] | undefined => {
  if (!Array.isArray(raw)) return undefined
  const items: TodoItem[] = []
  raw.forEach((entry, i) => {
    if (typeof entry !== 'object' || entry === null) return
    const e = entry as Record<string, unknown>
    const content = asText(e.content)
    const status = asStatus(e.status)
    if (content === undefined || status === undefined) return
    const before = previous.find(p => p.content === content)
    const base: TodoItem = before ?? { id: `t${i}`, content, status: 'pending' }
    const item = withStatus({ ...base, id: `t${i}`, activeForm: asText(e.activeForm) }, status, now)
    items.push(item)
  })
  return items
}

// Writes `items` as `writer`'s list, creating it when new.
export const setList = (
  lists: readonly ClaudeList[],
  writer: string,
  title: string,
  items: TodoItem[],
  now: number,
): ClaudeList[] => {
  const existing = lists.find(l => l.writer === writer)
  const next: ClaudeList = { writer, title, items, updatedAt: now, endedAt: existing?.endedAt }
  return existing === undefined ? [...lists, next] : lists.map(l => (l.writer === writer ? next : l))
}

// TaskCreate: input { subject, activeForm? }, result { task: { id } }.
export const applyTaskCreate = (items: readonly TodoItem[], input: unknown, result: unknown): TodoItem[] => {
  const i = (input ?? {}) as Record<string, unknown>
  const task = ((result ?? {}) as { task?: { id?: unknown; subject?: unknown } }).task
  const id = asText(task?.id)
  const content = asText(i.subject) ?? asText(task?.subject)
  if (id === undefined || content === undefined) return [...items]
  const item: TodoItem = { id, content, status: 'pending', activeForm: asText(i.activeForm) }
  return [...items.filter(t => t.id !== id), item]
}

// TaskUpdate: input { taskId, status?, subject?, activeForm? }. `deleted` removes it.
export const applyTaskUpdate = (items: readonly TodoItem[], input: unknown, now: number): TodoItem[] => {
  const i = (input ?? {}) as Record<string, unknown>
  const id = asText(i.taskId)
  if (id === undefined) return [...items]
  if (i.status === 'deleted') return items.filter(t => t.id !== id)
  const status = asStatus(i.status)
  return items.map(t => {
    if (t.id !== id) return t
    const renamed = { ...t, content: asText(i.subject) ?? t.content, activeForm: asText(i.activeForm) ?? t.activeForm }
    return status === undefined ? renamed : withStatus(renamed, status, now)
  })
}

// Pressing a task of your own: to do → in progress → done → to do.
export const cycleStatus = (s: TodoStatus): TodoStatus =>
  s === 'pending' ? 'in_progress' : s === 'in_progress' ? 'completed' : 'pending'

// Your tasks in the order the pane numbers them: open ones by creation, then done ones.
export const orderMine = (mine: readonly MyTask[]): MyTask[] => [
  ...mine.filter(t => t.status !== 'completed'),
  ...mine.filter(t => t.status === 'completed'),
]

export type InProgressRow = { key: string; label: string; who: string; startedAt?: number; isMine: boolean }

// Everything being worked on now. A subagent that ended stops counting.
export const inProgress = (lists: readonly ClaudeList[], mine: readonly MyTask[]): InProgressRow[] => [
  ...lists
    .filter(l => l.endedAt === undefined)
    .flatMap(l =>
      l.items
        .filter(t => t.status === 'in_progress')
        .map(t => ({ key: `${l.writer}:${t.id}`, label: t.activeForm ?? t.content, who: l.title, startedAt: t.startedAt, isMine: false })),
    ),
  ...mine
    .filter(t => t.status === 'in_progress')
    .map(t => ({ key: `mine:${t.id}`, label: t.content, who: 'you', startedAt: t.startedAt, isMine: true })),
]

// Drops lists with nothing in progress an hour after their last write or end.
export const expire = (lists: readonly ClaudeList[], now: number): ClaudeList[] =>
  lists.filter(l => {
    const isWorking = l.endedAt === undefined && l.items.some(t => t.status === 'in_progress')
    return isWorking || now - Math.max(l.updatedAt, l.endedAt ?? 0) <= LIST_TTL_MS
  })

export type Command =
  | { kind: 'open' }
  | { kind: 'close' }
  | { kind: 'clear' }
  | { kind: 'add'; text: string }
  | { kind: 'start' | 'done' | 'rm'; n: number }
  | { kind: 'usage'; text: string }

export const USAGE = 'Use /todo, /todo add <task>, /todo start|done|rm <number>, /todo clear or /todo close.'

export const parseCommand = (args: string): Command => {
  const trimmed = args.trim()
  const [word = '', ...rest] = trimmed.split(/\s+/)
  const tail = trimmed.slice(word.length).trim()
  switch (word.toLowerCase()) {
    case '':
    case 'open':
      return { kind: 'open' }
    case 'close':
      return { kind: 'close' }
    case 'clear':
      return { kind: 'clear' }
    case 'add':
      return tail === '' ? { kind: 'usage', text: 'Name the task, like /todo add Write release notes.' } : { kind: 'add', text: tail }
    case 'start':
    case 'done':
    case 'rm': {
      const n = Number(rest[0])
      if (rest.length !== 1 || !Number.isInteger(n) || n < 1) {
        return { kind: 'usage', text: `Give a task number, like /todo ${word.toLowerCase()} 2.` }
      }
      return { kind: word.toLowerCase() as 'start' | 'done' | 'rm', n }
    }
    default:
      return { kind: 'usage', text: USAGE }
  }
}

export const formatDuration = (ms: number): string => {
  const total = Math.max(0, Math.floor(ms / 1000))
  const h = Math.floor(total / 3600)
  const m = Math.floor((total % 3600) / 60)
  const s = String(total % 60).padStart(2, '0')
  return h > 0 ? `${h}:${String(m).padStart(2, '0')}:${s}` : `${m}:${s}`
}
