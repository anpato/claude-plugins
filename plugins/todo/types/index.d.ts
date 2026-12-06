export type TodoStatus = 'pending' | 'in_progress' | 'completed'

// One item of Claude's list, from the todo tool or a mirrored TodoWrite/TaskCreate.
export type TodoItem = {
  id: string
  content: string
  status: TodoStatus
  // What the item reads as while in progress ("Running the tests").
  activeForm?: string
  startedAt?: number
  endedAt?: number
}

// The list one loop keeps: the main conversation's or one subagent's.
export type ClaudeList = {
  // 'main' or the subagent's agentId.
  writer: string
  title: string
  items: TodoItem[]
  updatedAt: number
  // Set when a subagent ends: its items no longer count as in progress.
  endedAt?: number
}

// A task of your own, kept per project in the plugin's store.
export type MyTask = {
  id: string
  content: string
  status: TodoStatus
  createdAt: number
  startedAt?: number
  endedAt?: number
}

declare module 'claude-code' {
  interface McpToolInputs {
    mcp__todo__todos: {
      todos: { content: string; status: TodoStatus; activeForm?: string }[]
    }
  }

  interface PluginState {
    todo: {
      claude: ClaudeList[]
      // Subagent titles by agentId, from their Agent call's description.
      titles: Record<string, string>
      mine: MyTask[]
      // The store key of this project's tasks.
      projectKey: string
      tick: number
      isDoneCollapsed: boolean
      // Opened by itself once this session, so it doesn't reopen after a close.
      hasAutoOpened: boolean
      // Bumped after each add so the add field is drawn fresh and empty.
      addCount: number
    }
  }
}
