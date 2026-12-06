import { expect, test } from 'claude-code/testing'

import type { ClaudeList, MyTask, TodoItem } from '../types'
import {
  LIST_TTL_MS,
  applyTaskCreate,
  applyTaskUpdate,
  cycleStatus,
  expire,
  inProgress,
  orderMine,
  parseCommand,
  parseTodos,
  setList,
} from './model'

test('a todos list replaces the last one and stamps start and end times', () => {
  const first = parseTodos(
    [
      { content: 'Read the code', status: 'in_progress', activeForm: 'Reading the code' },
      { content: 'Fix it', status: 'pending' },
    ],
    [],
    1000,
  )
  expect(first).toEqual([
    { id: 't0', content: 'Read the code', status: 'in_progress', activeForm: 'Reading the code', startedAt: 1000, endedAt: undefined },
    { id: 't1', content: 'Fix it', status: 'pending', activeForm: undefined },
  ])

  // The same item, still in progress, keeps its start; a finished one gets an end.
  const second = parseTodos(
    [
      { content: 'Read the code', status: 'completed' },
      { content: 'Fix it', status: 'in_progress' },
    ],
    first ?? [],
    5000,
  )
  expect(second?.[0]).toMatchObject({ status: 'completed', startedAt: 1000, endedAt: 5000 })
  expect(second?.[1]).toMatchObject({ status: 'in_progress', startedAt: 5000 })
})

test('malformed todos are skipped, and a non-list is refused', () => {
  expect(parseTodos('nope', [], 0)).toBeUndefined()
  expect(parseTodos([null, { content: '' , status: 'pending' }, { content: 'ok', status: 'later' }, { content: 'kept', status: 'pending' }], [], 0)).toEqual([
    { id: 't3', content: 'kept', status: 'pending', activeForm: undefined },
  ])
})

test('TaskCreate then TaskUpdate fold into one item, and deleted removes it', () => {
  const created = applyTaskCreate([], { subject: 'Run tests', activeForm: 'Running tests' }, { task: { id: '7', subject: 'Run tests' } })
  expect(created).toEqual([{ id: '7', content: 'Run tests', status: 'pending', activeForm: 'Running tests' }])
  const started = applyTaskUpdate(created, { taskId: '7', status: 'in_progress' }, 2000)
  expect(started[0]).toMatchObject({ status: 'in_progress', startedAt: 2000 })
  // An update for an unknown task, or without an id, changes nothing.
  expect(applyTaskUpdate(started, { taskId: '9', status: 'completed' }, 3000)).toEqual(started)
  expect(applyTaskUpdate(started, { status: 'completed' }, 3000)).toEqual(started)
  expect(applyTaskUpdate(started, { taskId: '7', status: 'deleted' }, 3000)).toEqual([])
  // A create whose result has no id is ignored.
  expect(applyTaskCreate([], { subject: 'x' }, {})).toEqual([])
})

test('your task cycles to do, in progress, done, to do', () => {
  expect(cycleStatus('pending')).toBe('in_progress')
  expect(cycleStatus('in_progress')).toBe('completed')
  expect(cycleStatus('completed')).toBe('pending')
})

const task = (id: string, status: MyTask['status']): MyTask => ({ id, content: id, status, createdAt: 0 })

test('your tasks are numbered open first, then done', () => {
  expect(orderMine([task('a', 'completed'), task('b', 'pending'), task('c', 'in_progress')]).map(t => t.id)).toEqual(['b', 'c', 'a'])
})

const item = (id: string, status: TodoItem['status'], activeForm?: string): TodoItem => ({ id, content: `do ${id}`, status, activeForm })

test('in progress gathers both lists and skips subagents that ended', () => {
  let lists: ClaudeList[] = setList([], 'main', 'Claude', [item('1', 'in_progress', 'Doing 1'), item('2', 'pending')], 0)
  lists = setList(lists, 'a1', 'Find the bug', [item('1', 'in_progress')], 0)
  lists = setList(lists, 'a2', 'Old agent', [item('1', 'in_progress')], 0).map(l => (l.writer === 'a2' ? { ...l, endedAt: 10 } : l))
  const rows = inProgress(lists, [task('m', 'in_progress'), task('n', 'pending')])
  expect(rows.map(r => [r.label, r.who])).toEqual([
    ['Doing 1', 'Claude'],
    ['do 1', 'Find the bug'],
    ['m', 'you'],
  ])
})

test('a list with nothing in progress expires an hour after its last write', () => {
  const idle = setList([], 'main', 'Claude', [item('1', 'completed')], 0)
  const busy = setList([], 'a1', 'Busy', [item('1', 'in_progress')], 0)
  const lists = [...idle, ...busy]
  expect(expire(lists, LIST_TTL_MS).length).toBe(2)
  expect(expire(lists, LIST_TTL_MS + 1).map(l => l.writer)).toEqual(['a1'])
  // An ended subagent's in-progress item no longer keeps its list.
  expect(expire([{ ...busy[0]!, endedAt: 0 }], LIST_TTL_MS + 1)).toEqual([])
})

test('commands parse, and bad ones explain themselves', () => {
  expect(parseCommand('')).toEqual({ kind: 'open' })
  expect(parseCommand('  add  Write release notes ')).toEqual({ kind: 'add', text: 'Write release notes' })
  expect(parseCommand('DONE 2')).toEqual({ kind: 'done', n: 2 })
  expect(parseCommand('rm 1')).toEqual({ kind: 'rm', n: 1 })
  expect(parseCommand('add')).toMatchObject({ kind: 'usage' })
  expect(parseCommand('start x')).toMatchObject({ kind: 'usage', text: 'Give a task number, like /todo start 2.' })
  expect(parseCommand('start 0')).toMatchObject({ kind: 'usage' })
  expect(parseCommand('frobnicate')).toMatchObject({ kind: 'usage' })
})
