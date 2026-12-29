import { describe, it, expect, beforeEach, vi } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'
import { mapDbTasks, useConversationStore } from './conversation'
import { i18n } from '@/i18n'
import type { ToolCallRecord, DbMessage, DbTask } from '@/types'

function makeDbMessage(over: Partial<DbMessage> = {}): DbMessage {
  return {
    message_id: 'm1',
    role: 'user',
    content: 'hello',
    tool_calls: [],
    created_at: '2026-01-01T00:00:00Z',
    ...over,
  }
}

describe('conversation store - per-conversation runtime', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    // appendDelta persists a draft on every streaming turn — without
    // clearing localStorage the previous test's draft leaks into the next
    // one (loadHistory would recover it as an extra message).
    localStorage.clear()
  })

  it('isolates messages between conversations', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.addMessage({ id: '1', role: 'user', content: 'in A', timestamp: 1 })

    store.startConversation('conv-b')
    store.addMessage({ id: '2', role: 'user', content: 'in B', timestamp: 2 })

    // Switch back to A
    store.startConversation('conv-a')

    expect(store.messages.length).toBe(1)
    expect(store.messages[0].content).toBe('in A')
  })

  it('preserves streaming state when switching away and back', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendDelta('partial ', undefined, 'conv-a')
    store.appendDelta('response', undefined, 'conv-a')

    // Switch to B
    store.startConversation('conv-b')
    expect(store.streamingContent).toBe('')

    // Switch back to A
    store.startConversation('conv-a')
    expect(store.streamingContent).toBe('partial response')
    expect(store.isStreaming).toBe(true)
  })

  it('appendDelta with targetId updates the correct conversation', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.startConversation('conv-b')

    // Append to A while B is active
    store.appendDelta('text for A', undefined, 'conv-a')

    expect(store.streamingContent).toBe('') // B is active, no streaming
    // Switch to A to verify
    store.startConversation('conv-a')
    expect(store.streamingContent).toBe('text for A')
  })

  it('appendDelta with taskId routes to streamingByTask', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendDelta('task text ', 'task-1', 'conv-a')
    store.appendDelta('more', 'task-1', 'conv-a')

    // Global streamingContent should be empty (text went to per-task buffer)
    expect(store.streamingContent).toBe('')
    expect(store.isStreaming).toBe(true)
    expect(store.taskStreamingText('task-1')).toBe('task text more')
  })

  it('hasStreamingContent checks specific conversation', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.startConversation('conv-b')

    store.appendDelta('streaming in A', undefined, 'conv-a')

    expect(store.hasStreamingContent('conv-a')).toBe(true)
    expect(store.hasStreamingContent('conv-b')).toBe(false)
  })

  it('getActiveToolCalls returns calls for the specified conversation', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.startConversation('conv-b')

    const call: ToolCallRecord = {
      callId: 'call-1',
      tool: 'shell',
      input: {},
      status: 'running',
    }
    store.addToolCall(call, 'conv-a')

    expect(store.getActiveToolCalls('conv-a')).toHaveLength(1)
    expect(store.getActiveToolCalls('conv-b')).toHaveLength(0)
  })

  it('streamingIds tracks which conversations are streaming', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.startConversation('conv-b')

    store.appendDelta('text', undefined, 'conv-a')
    expect(store.streamingIds['conv-a']).toBe(true)
    expect(store.streamingIds['conv-b']).toBeUndefined()

    // Finalize streaming in A
    store.finalizeStreaming('msg-1', undefined, 'conv-a')
    expect(store.streamingIds['conv-a']).toBeUndefined()
  })

  it('finalizeStreaming with taskId clears per-task buffer', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendDelta('task text', 'task-1', 'conv-a')

    store.finalizeStreaming('msg-1', 'task-1', 'conv-a')

    expect(store.taskStreamingText('task-1')).toBe('')
  })

  it('applySync restores streaming state on reconnect', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')

    // Simulate sync from server
    store.applySync('conv-a', {
      streamingContent: 'restored text',
      toolCalls: [{
        callId: 'c1',
        tool: 'shell',
        input: {},
        status: 'running',
      }],
    })

    expect(store.streamingContent).toBe('restored text')
    expect(store.isStreaming).toBe(true)
    expect(store.activeToolCalls).toHaveLength(1)
  })

  it('applySync does not overwrite existing live streaming', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendDelta('live delta', undefined, 'conv-a')

    // Sync arrives but should not overwrite (we already have live content)
    store.applySync('conv-a', {
      streamingContent: 'sync text',
      toolCalls: [],
    })

    expect(store.streamingContent).toBe('live delta')
  })

  it('loadHistory loads into the specified conversation', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.startConversation('conv-b')

    // Load history into A while B is active
    const msgs = [makeDbMessage({ message_id: 'h1', content: 'history A' })]
    store.loadHistory(msgs, 'conv-a')

    // B is active, should have no messages
    expect(store.messages).toHaveLength(0)

    // Switch to A
    store.startConversation('conv-a')
    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].content).toBe('history A')
  })

  it('loadHistory maps model_name onto messages', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.loadHistory([makeDbMessage({
      message_id: 'h1',
      role: 'assistant',
      content: 'auto reply',
      model_name: 'claude-sonnet-5',
    })], 'conv-a')
    expect(store.messages[0].modelName).toBe('claude-sonnet-5')
  })

  it('loadHistory maps token_count onto messages', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.loadHistory([makeDbMessage({
      message_id: 'h1',
      role: 'assistant',
      content: 'reply',
      token_count: 42,
    })], 'conv-a')
    expect(store.messages[0].tokenCount).toBe(42)
  })

  it('loadHistory leaves tokenCount unset on legacy null rows', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.loadHistory([makeDbMessage({
      message_id: 'h1',
      role: 'assistant',
      content: 'reply',
      token_count: null,
    })], 'conv-a')
    expect(store.messages[0].tokenCount).toBeUndefined()
  })

  it('setMessageTokenCount sets by message id and ignores unknown ids', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.loadHistory([makeDbMessage({
      message_id: 'h1',
      role: 'assistant',
      content: 'reply',
    })], 'conv-a')

    store.setMessageTokenCount('h1', 99)
    expect(store.messages[0].tokenCount).toBe(99)

    // The turn_token_usage frame can beat a reload — an id not in the list
    // must be a no-op, never a crash or a phantom message.
    store.setMessageTokenCount('missing', 5)
    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].tokenCount).toBe(99)
  })

  it('stream_end message carries the model from model_selected', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    // model_selected: auto routing resolved tier "mid" → model
    store.setModelInfo('mid', 'claude-sonnet-5', 'conv-a')
    store.appendDelta('auto reply', undefined, 'conv-a')

    store.pushStreamingMessage('assistant-1', undefined, false, 'conv-a')
    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].modelTier).toBe('mid')
    expect(store.messages[0].modelName).toBe('claude-sonnet-5')
  })

  it('setTasks targets the specified conversation', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.startConversation('conv-b')

    const tasks: DbTask[] = [{
      task_id: 't1',
      title: 'Task A',
      status: 'running',
    }]
    store.setTasks(tasks, 'conv-a')

    expect(store.tasks).toHaveLength(0) // B is active

    store.startConversation('conv-a')
    expect(store.tasks).toHaveLength(1)
    expect(store.tasks[0].title).toBe('Task A')
  })

  it('reset clears all runtimes', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.addMessage({ id: '1', role: 'user', content: 'A', timestamp: 1 })
    store.appendDelta('stream', undefined, 'conv-a')

    store.startConversation('conv-b')
    store.addMessage({ id: '2', role: 'user', content: 'B', timestamp: 2 })

    store.reset()

    expect(store.conversationId).toBeNull()
    expect(store.messages).toHaveLength(0)
    expect(Object.keys(store.streamingIds).length).toBe(0)
  })

  it('removeRuntime removes a single conversation', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.addMessage({ id: '1', role: 'user', content: 'A', timestamp: 1 })

    store.startConversation('conv-b')
    store.removeRuntime('conv-a')

    // B is active, unaffected
    expect(store.messages).toHaveLength(0)
    // A is gone
    store.startConversation('conv-a')
    expect(store.messages).toHaveLength(0)
  })

  it('clearStreamingState targets specific conversation', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendDelta('streaming A', undefined, 'conv-a')

    store.startConversation('conv-b')
    store.appendDelta('streaming B', undefined, 'conv-b')

    // Clear A while B is active
    store.clearStreamingState('conv-a')

    expect(store.streamingContent).toBe('streaming B') // B unaffected

    store.startConversation('conv-a')
    expect(store.streamingContent).toBe('')
    expect(store.isStreaming).toBe(false)
  })

  it('main stream_end keeps parallel task streams alive', () => {
    // A main-stream stream_end must not wipe task streams still running:
    // the per-task buffer and streaming flag survive. A snapshot with no
    // text, no tool calls and no images/files is skipped — pushing it would
    // create a blank assistant bubble (the abort flow produces exactly such
    // empty final stream_ends).
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendDelta('task text ', 'task-1', 'conv-a')
    store.appendDelta('task more', 'task-1', 'conv-a')

    store.pushStreamingMessage('assistant-1', undefined, false, 'conv-a')

    expect(store.messages).toHaveLength(0)
    // Task stream still intact
    expect(store.taskStreamingText('task-1', 'conv-a')).toBe('task text task more')
    expect(store.isStreaming).toBe(true)

    // The task's own stream_end clears its buffer
    store.finalizeStreaming('assistant-1', 'task-1', 'conv-a')
    expect(store.taskStreamingText('task-1', 'conv-a')).toBe('')
    expect(store.isStreaming).toBe(false)
  })

  it('main stream_end with parallel tasks drains snapshotted media and finished cards', () => {
    // The snapshot copies images/attachments/terminal cards into the message;
    // the live buffers must be drained with it. Left in place, the task's
    // stream_end residual push (_finalizeTurnIfIdle) re-sends the same
    // media in a second bubble, and finished cards ride along into the next
    // turn's snapshot.
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendDelta('report ready', undefined, 'conv-a')
    store.addStreamingImages([{ id: 'i1', url: '/api/media/p/c/shot.png', alt: 'shot' }], 'conv-a')
    store.addStreamingFiles([{
      id: 'f1',
      url: '/api/media/p/c/report.csv',
      name: 'report.csv',
      media_type: 'text/csv',
      size: 42,
    }], 'conv-a')
    store.addToolCall({ callId: 'tc-1', tool: 'shell', input: {}, status: 'running' }, 'conv-a')
    store.completeToolCall('tc-1', { exit_code: 0 }, 'done', 'conv-a')
    // a parallel task keeps the turn alive after the main stream_end
    store.appendDelta('task text', 'task-1', 'conv-a')

    store.pushStreamingMessage('assistant-1', undefined, false, 'conv-a')

    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].images).toHaveLength(1)
    expect(store.messages[0].attachments).toHaveLength(1)
    expect(store.messages[0].toolCalls).toHaveLength(1)
    // drained with the snapshot — nothing left for a residual push
    expect(store.streamingImages).toHaveLength(0)
    expect(store.activeToolCalls).toHaveLength(0)

    // The task's stream_end must not produce a second bubble re-sending
    // the same image/attachment.
    store.finalizeStreaming('assistant-2', 'task-1', 'conv-a')
    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].images).toHaveLength(1)
    expect(store.messages[0].attachments).toHaveLength(1)
  })

  it('task round winds down when the last task completes', () => {
    // Mid-run-injection sequence: a task's stream_end can arrive BEFORE its
    // task_completed (the agent emits them in that order) — at stream_end the
    // task is still pending, so no wind-down (correct: the turn isn't over).
    // But when the last task later turns terminal, nothing else fires: the
    // finished tool card keeps activeToolCalls non-empty, and without the
    // finalizeStreaming/updateTask idle re-check the turn stays "running"
    // forever (spinning Stop button) while the next turn snapshots the done
    // task's cards into a fresh message.
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.startThinking('conv-a')
    store.setTasks([{ task_id: 't1', title: 'Plan', status: 'pending' }], 'conv-a')

    store.addToolCall({ callId: 'c1', tool: 'shell', input: {}, status: 'running', taskId: 't1' }, 'conv-a')
    store.completeToolCall('c1', { exit_code: 0 }, 'done', 'conv-a')
    expect(store.isStreaming).toBe(true) // turn still live

    // Task stream ends before task_completed arrives
    store.finalizeStreaming('assistant-1', 't1', 'conv-a')
    expect(store.isStreaming).toBe(true) // plan still active — no wind-down yet

    // Last task completes — the turn's true end
    store.updateTask('t1', { status: 'completed' }, 'conv-a')
    expect(store.isStreaming).toBe(false)
    expect(store.streamingIds['conv-a']).toBeUndefined()
    expect(store.activeToolCalls).toHaveLength(0)
  })

  it('failed task with stranded stream buffer does not leak red X into next turn', () => {
    // Regression: agent-core's _execute_and_finish crash path emits task_failed
    // WITHOUT the task's own stream_end. The stranded per-task buffer kept
    // hasParallelTasks true at turn end, so clearStreamingState was skipped and
    // the failed/skipped plan leaked into the next turn — a retried task then
    // never repainted (permanent red X + grey-skipped).
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.setTasks([
      { task_id: 'A1', title: 'Task A', status: 'pending' },
      { task_id: 'B1', title: 'Task B', status: 'pending', depends_on: ['A1'] },
    ], 'conv-a')

    // Task A streams some text, then crashes (no stream_end for A1).
    store.appendDelta('partial output', 'A1', 'conv-a')
    store.updateTask('A1', { status: 'failed', error: 'crash' }, 'conv-a')
    store.updateTask('B1', { status: 'skipped', error: 'Skipped: dependency failed' }, 'conv-a')
    expect(store.taskStreamingText('A1', 'conv-a')).toBe('') // buffer dropped

    // Main stream_end: with no stranded buffer, the turn winds down cleanly.
    store.pushStreamingMessage('assistant-1', 'summary', false, 'conv-a')
    expect(store.tasks).toHaveLength(0)

    // Next turn starts clean — no stale red X / grey-skipped plan.
    store.startThinking('conv-a')
    expect(store.tasks).toHaveLength(0)
  })

  it('task_completed clears the task buffer and winds down (stream_end race)', () => {
    // task_completed can arrive BEFORE its task stream_end (event reordering).
    // Completion is the task's true end: the per-task buffer must be dropped
    // (the stream can no longer deliver more text) and the turn winds down,
    // not wait for a stream_end that may never come (crash path).
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.startThinking('conv-a')
    store.setTasks([{ task_id: 't1', title: 'Plan', status: 'running' }], 'conv-a')
    store.appendDelta('partial task text', 't1', 'conv-a')

    store.updateTask('t1', { status: 'completed' }, 'conv-a')
    expect(store.isStreaming).toBe(false)
    expect(store.taskStreamingText('t1', 'conv-a')).toBe('')

    // A late stream_end is idempotent — nothing to wind down again.
    store.finalizeStreaming('assistant-1', 't1', 'conv-a')
    expect(store.isStreaming).toBe(false)
    expect(store.taskStreamingText('t1', 'conv-a')).toBe('')
  })

  it('appendDelta guards falsy deltas', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendDelta('real text', undefined, 'conv-a')
    // A malformed frame without `delta` must not append "undefined"
    store.appendDelta('' as string, undefined, 'conv-a')
    expect(store.streamingContent).toBe('real text')
  })

  it('real tool failure snapshot is pushed despite empty text', () => {
    // A tool that genuinely failed (not aborted) has no text — its error
    // tool card IS the turn's output and must be pushed, not skipped as an
    // "empty snapshot" (the skip exists only for abort duplicates).
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.addToolCall({
      callId: 'tc-1',
      tool: 'code_executor',
      input: { code: 'raise' },
      status: 'running',
    }, 'conv-a')
    store.completeToolCall('tc-1', { error: 'boom' }, 'error', 'conv-a')

    store.pushStreamingMessage('assistant-1', undefined, false, 'conv-a')

    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].toolCalls?.[0].status).toBe('error')
  })

  it('abort bubble uses the localized stop reason when the caller passes none', () => {
    // ChatPanel's Stop handler calls abortStreaming() with no reason; the
    // bubble content must come from the locale, not a hard-coded string.
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.addToolCall({
      callId: 'tc-1',
      tool: 'code_executor',
      input: {},
      status: 'running',
    }, 'conv-a')

    store.abortStreaming(undefined, 'conv-a')
    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].content).toBe(i18n.global.t('conversationStore.abortStopped'))
  })

  it('abort snapshot marks the turn so the final stream_end is skipped', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendDelta('partial text', undefined, 'conv-a')
    store.addToolCall({
      callId: 'tc-1',
      tool: 'code_executor',
      input: { code: 'x' },
      status: 'running',
    }, 'conv-a')

    // Stop: pushes the abort snapshot (text + error cards)…
    store.abortStreaming('工具调用已停止', 'conv-a')
    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].isError).toBe(true)

    // …and the server's final stream_end finds nothing new to render.
    store.pushStreamingMessage('assistant-1', undefined, false, 'conv-a')
    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].id.startsWith('abort-')).toBe(true)
  })

  it('server stream_end after Stop on a parallel-task turn pushes no blank duplicate', () => {
    // Stop snapshots the turn (text + done card) while a task buffer keeps
    // the runtime alive. The server's terminal stream_end then finds the
    // done card still in activeToolCalls ('done' is not error/interrupted,
    // so noFreshTools is false) and pushes a text-less bubble repeating the
    // card — the abort bubble already carries it.
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.addToolCall({
      callId: 'tc-1',
      tool: 'shell',
      input: {},
      status: 'running',
      taskId: 'task-1',
    }, 'conv-a')
    store.completeToolCall('tc-1', { exit_code: 0 }, 'done', 'conv-a')
    store.appendDelta('task text', 'task-1', 'conv-a')

    store.abortStreaming('工具调用已停止', 'conv-a')
    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].toolCalls).toHaveLength(1)

    // The server's final stream_end must be skipped as a duplicate.
    store.finalizeStreaming('assistant-1', undefined, 'conv-a')
    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].id.startsWith('abort-')).toBe(true)
  })

  it('new content clears the abort snapshot flag', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendDelta('partial', undefined, 'conv-a')
    store.abortStreaming('stop', 'conv-a')
    // A fresh turn starts streaming — the abort marker must be gone, so a
    // genuinely failed tool in this new turn is not mistaken for a
    // duplicate abort snapshot.
    store.appendDelta('next turn', undefined, 'conv-a')
    store.addToolCall({
      callId: 'tc-1',
      tool: 'code_executor',
      input: {},
      status: 'running',
    }, 'conv-a')
    store.completeToolCall('tc-1', { error: 'boom' }, 'error', 'conv-a')

    store.pushStreamingMessage('assistant-2', undefined, false, 'conv-a')
    expect(store.messages).toHaveLength(2) // abort msg + new turn snapshot
  })

  it('addStreamingFiles snapshots into the finalized message attachments', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendDelta('report ready', undefined, 'conv-a')
    store.addStreamingFiles([{
      id: 'f1',
      url: '/api/media/p/c/report.csv',
      name: 'report.csv',
      media_type: 'text/csv',
      size: 42,
    }], 'conv-a')

    store.pushStreamingMessage('assistant-1', undefined, false, 'conv-a')

    const msg = store.messages[0]
    expect(msg.attachments).toHaveLength(1)
    expect(msg.attachments![0].name).toBe('report.csv')
    // buffered files must not leak into the next turn
    store.appendDelta('next turn', undefined, 'conv-a')
    expect(store.streamingContent).toBe('next turn')
  })

  it('addStreamingFiles replaces a same-name deliverable instead of stacking', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.addStreamingFiles([{
      id: 'f1',
      url: '/api/media/p/c/code1.html',
      name: 'web-slides.html',
      media_type: 'text/html',
      size: 10,
    }], 'conv-a')
    store.addStreamingFiles([{
      id: 'f2',
      url: '/api/media/p/c/code2.html',
      name: 'web-slides.html',
      media_type: 'text/html',
      size: 12,
    }, {
      id: 'f3',
      url: '/api/media/p/c/code1.csv',
      name: 'data.csv',
      media_type: 'text/csv',
      size: 5,
    }], 'conv-a')

    store.pushStreamingMessage('assistant-1', undefined, false, 'conv-a')
    const msg = store.messages[0]
    expect(msg.attachments).toHaveLength(2)
    expect(msg.attachments!.find((a) => a.name === 'web-slides.html')!.id).toBe('f2')
  })

  it('streamingFiles are cleared with the rest of streaming state', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.addStreamingFiles([{
      id: 'f1',
      url: '/api/media/p/c/report.csv',
      name: 'report.csv',
      media_type: 'text/csv',
      size: 42,
    }], 'conv-a')

    store.clearStreamingState('conv-a')

    store.addStreamingFiles([{
      id: 'f1',
      url: '/api/media/p/c/report.csv',
      name: 'report.csv',
      media_type: 'text/csv',
      size: 42,
    }], 'conv-a')
    store.pushStreamingMessage('assistant-2', undefined, false, 'conv-a')
    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].attachments).toHaveLength(1)
  })

  it('images and files both snapshot into one message', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendDelta('analysis done', undefined, 'conv-a')
    store.addStreamingImages([{ id: 'i1', url: '/api/media/p/c/shot.png', alt: 'shot' }], 'conv-a')
    store.addStreamingFiles([{
      id: 'f1',
      url: '/api/media/p/c/data.json',
      name: 'data.json',
      media_type: 'application/json',
      size: 2,
    }], 'conv-a')

    store.pushStreamingMessage('assistant-3', undefined, false, 'conv-a')

    const msg = store.messages[0]
    expect(msg.images).toHaveLength(1)
    expect(msg.attachments).toHaveLength(1)
  })

  it('second Stop before abort_ack pushes no duplicate abort message', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendDelta('partial', undefined, 'conv-a')
    store.addToolCall({
      callId: 'tc-1',
      tool: 'code_executor',
      input: {},
      status: 'running',
    }, 'conv-a')

    store.abortStreaming('stop', 'conv-a')
    expect(store.messages).toHaveLength(1)

    // Parallel-task streaming keeps isStreaming alive, so the Stop button
    // stays visible — a second click before abort_ack arrives must not
    // append a second abort bubble.
    store.abortStreaming('stop again', 'conv-a')
    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].content).toBe('partial')
  })

  it('applySync resets the abort snapshot flag for live content', () => {
    // Half-open connection: Stop pushes the abort snapshot locally while the
    // server turn actually kept running. Reconnect sync restores live state —
    // a later all-failed stream_end of THAT turn must not be skipped as an
    // abort duplicate.
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendDelta('partial', undefined, 'conv-a')
    store.abortStreaming('stop', 'conv-a')

    store.applySync('conv-a', {
      streamingContent: 'restored live text',
      toolCalls: [],
    })
    store.appendDelta(' continues', undefined, 'conv-a')
    store.addToolCall({
      callId: 'tc-1',
      tool: 'code_executor',
      input: {},
      status: 'running',
    }, 'conv-a')
    store.completeToolCall('tc-1', { error: 'boom' }, 'error', 'conv-a')

    store.pushStreamingMessage('assistant-2', undefined, false, 'conv-a')
    expect(store.messages).toHaveLength(2) // abort msg + real failure snapshot
    expect(store.messages[1].toolCalls?.[0].status).toBe('error')
  })

  it('loadHistory keeps messages pushed after the history snapshot', () => {
    // Reconnect race: the final stream_end message was pushed while the
    // history GET was in flight — the server persists it only AFTER pushing
    // it, so it sits in neither history nor the draft. The non-streaming
    // branch must not drop the just-finished answer.
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.addMessage({
      id: 'live-final',
      role: 'assistant',
      content: 'just finished',
      timestamp: Date.now() + 1000,
    })

    store.loadHistory([makeDbMessage({
      message_id: 'h1',
      role: 'user',
      content: 'older question',
      created_at: '2026-01-01T00:00:00Z',
    })], 'conv-a')

    expect(store.messages.map((m) => m.id)).toEqual(['h1', 'live-final'])
  })

  it('switch away and back restores attachment chips from history', () => {
    // The plain repro: a finished turn's file chips must reappear after the
    // conversation is reloaded from the server on switch-back.
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendDelta('report ready', undefined, 'conv-a')
    store.addStreamingFiles([{
      id: 'f1',
      url: '/api/media/p/c/report.csv',
      name: 'report.csv',
      media_type: 'text/csv',
      size: 42,
    }], 'conv-a')
    store.pushStreamingMessage('srv-1', undefined, false, 'conv-a')
    expect(store.messages[0].attachments).toHaveLength(1)

    store.startConversation('conv-b')
    store.startConversation('conv-a')

    const att = {
      id: 'f1',
      url: '/api/media/p/c/report.csv',
      name: 'report.csv',
      media_type: 'text/csv',
      size: 42,
    }
    store.loadHistory([
      makeDbMessage({
        message_id: 'u1', role: 'user', content: 'make a report',
        created_at: '2026-01-01T00:00:00Z',
      }),
      makeDbMessage({
        message_id: 'srv-1', role: 'assistant', content: 'report ready',
        created_at: '2026-01-01T00:00:01Z',
        attachments: [att],
      }),
    ], 'conv-a')

    const final = store.messages.find((m) => m.id === 'srv-1')
    expect(final?.attachments).toHaveLength(1)
    expect(final?.attachments?.[0].name).toBe('report.csv')
  })

  it('loadHistory keeps a local attachment message history does not cover', () => {
    // Late deliverable: file_output landed AFTER the turn's terminal
    // stream_end, so the server never persisted it — the frontend folded it
    // into a client-only `final-` bubble. The age-based straggler rule would
    // drop it (its timestamp predates the last history row when the server
    // clock leads), silently taking the download chips with it. A local
    // message carrying attachments the history rows lack must survive.
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.addMessage({
      id: 'final-1',
      role: 'assistant',
      content: '',
      timestamp: Date.parse('2026-01-01T00:00:01Z') - 500, // older than lastTs
      attachments: [{
        id: 'f1',
        url: '/api/media/p/c/report.csv',
        name: 'report.csv',
        media_type: 'text/csv',
        size: 42,
      }],
    })

    store.loadHistory([
      makeDbMessage({
        message_id: 'u1', role: 'user', content: 'make a report',
        created_at: '2026-01-01T00:00:00Z',
      }),
      makeDbMessage({
        message_id: 'srv-1', role: 'assistant', content: 'done',
        created_at: '2026-01-01T00:00:01Z',
      }),
    ], 'conv-a')

    expect(store.messages.map((m) => m.id)).toEqual(['u1', 'srv-1', 'final-1'])
    expect(store.messages[2].attachments).toHaveLength(1)
  })

  it('loadHistory drops a local attachment message already covered by history', () => {
    // Same late-deliverable bubble, but the server DID persist the files
    // (they landed before the final stream_end, or a teardown merge caught
    // them). Keeping both would render the same chip twice.
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.addMessage({
      id: 'final-1',
      role: 'assistant',
      content: '',
      timestamp: Date.parse('2026-01-01T00:00:01Z') - 500,
      attachments: [{
        id: 'f1',
        url: '/api/media/p/c/report.csv',
        name: 'report.csv',
        media_type: 'text/csv',
        size: 42,
      }],
    })

    store.loadHistory([
      makeDbMessage({
        message_id: 'u1', role: 'user', content: 'make a report',
        created_at: '2026-01-01T00:00:00Z',
      }),
      makeDbMessage({
        message_id: 'srv-1', role: 'assistant', content: 'done',
        created_at: '2026-01-01T00:00:01Z',
        attachments: [{
          id: 'f1',
          url: '/api/media/p/c/report.csv',
          name: 'report.csv',
          media_type: 'text/csv',
          size: 42,
        }],
      }),
    ], 'conv-a')

    expect(store.messages.map((m) => m.id)).toEqual(['u1', 'srv-1'])
  })

  it('loadHistory streaming branch unregisters a deduped injection', () => {
    // A turn is live (isStreaming) and the server already persisted the
    // injected message — the content-match dedup drops the optimistic copy,
    // and the stale pendingInjected entry must go too, or confirmInjected's
    // content-fallback could latch onto it for a later, genuinely-new
    // injection of the same text.
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.startThinking('conv-a') // turn is live
    store.addMessage({
      id: 'opt-inj',
      role: 'user',
      content: 'injected instruction',
      timestamp: Date.now(),
    })
    store.registerInjectedMessage('opt-inj', 'injected instruction', 'conv-a')

    store.loadHistory([makeDbMessage({
      message_id: 'h1',
      role: 'user',
      content: 'injected instruction',
      created_at: new Date(Date.now() + 5000).toISOString(),
    })], 'conv-a')

    expect(store.messages.map((m) => m.id)).toEqual(['h1'])
    expect(store.pendingInjected.length).toBe(0)
  })

  it('identical rapid-fire injections match FIFO, not by content only', () => {
    // Two messages with the SAME text sent while the agent runs: the server
    // ack (input_queued) echoes only content + a per-entry message_id, so the
    // store must bind each ack to the oldest still-unmatched entry of that
    // content. Content-only matching would stamp both acks onto the first
    // entry (or, without a serverId, never disambiguate).
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.registerInjectedMessage('opt-1', 'same text', 'conv-a')
    store.registerInjectedMessage('opt-2', 'same text', 'conv-a')

    // First ack binds to opt-1 (oldest unmatched), second to opt-2.
    store.markInputQueued('srv-1', 'same text', 'conv-a')
    store.markInputQueued('srv-2', 'same text', 'conv-a')

    expect(store.pendingInjected).toEqual([
      { optimisticId: 'opt-1', content: 'same text', serverId: 'srv-1' },
      { optimisticId: 'opt-2', content: 'same text', serverId: 'srv-2' },
    ])
  })

  it('confirmInjected with duplicate content prefers the exact serverId', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.addMessage({ id: 'opt-1', role: 'user', content: 'dup', timestamp: 1 })
    store.addMessage({ id: 'opt-2', role: 'user', content: 'dup', timestamp: 2 })
    store.registerInjectedMessage('opt-1', 'dup', 'conv-a')
    store.registerInjectedMessage('opt-2', 'dup', 'conv-a')
    store.markInputQueued('srv-1', 'dup', 'conv-a')
    store.markInputQueued('srv-2', 'dup', 'conv-a')

    // Confirm the SECOND entry — an exact serverId match must win over the
    // content fallback (which would otherwise latch onto opt-1).
    store.confirmInjected('srv-2', 'dup', 'conv-a')

    expect(store.messages.some((m) => m.id === 'srv-2')).toBe(true)
    expect(store.pendingInjected).toEqual([
      { optimisticId: 'opt-1', content: 'dup', serverId: 'srv-1' },
    ])
  })

  it('rejectInjected with duplicate content prefers the exact serverId', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.addMessage({ id: 'opt-1', role: 'user', content: 'dup', timestamp: 1 })
    store.addMessage({ id: 'opt-2', role: 'user', content: 'dup', timestamp: 2 })
    store.registerInjectedMessage('opt-1', 'dup', 'conv-a')
    store.registerInjectedMessage('opt-2', 'dup', 'conv-a')
    store.markInputQueued('srv-1', 'dup', 'conv-a')
    store.markInputQueued('srv-2', 'dup', 'conv-a')

    // The watchdog path rejects by message_id — must settle opt-2, not opt-1.
    store.rejectInjected('dup', 'was not processed', 'conv-a', 'srv-2')

    expect(store.messages.some((m) => m.content.includes('was not processed'))).toBe(true)
    expect(store.pendingInjected).toEqual([
      { optimisticId: 'opt-1', content: 'dup', serverId: 'srv-1' },
    ])
  })

  it('rejectAllPendingInjected settles acked entries too', () => {
    // A turn-level WS error rejects everything still pending. An entry the
    // server already ACKed (serverId stamped by input_queued) never matches
    // the content-against-null fallback — without passing its serverId the
    // entry stays pending forever and never receives the failure notice.
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.addMessage({
      id: 'opt-1',
      role: 'user',
      content: 'typed while running',
      timestamp: 1,
    })
    store.registerInjectedMessage('opt-1', 'typed while running', 'conv-a')
    store.markInputQueued('srv-1', 'typed while running', 'conv-a')
    expect(store.pendingInjected).toEqual([
      { optimisticId: 'opt-1', content: 'typed while running', serverId: 'srv-1' },
    ])

    store.rejectAllPendingInjected('服务器错误，消息未处理', 'conv-a')

    expect(store.pendingInjected).toEqual([])
    expect(store.messages[0].content).toContain('服务器错误，消息未处理')
  })

  it('loadHistory drops stale local messages older than the history tail', () => {
    // Compression replaced old rows with a summary line — stale local copies
    // from before the summary must not resurrect alongside it.
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.addMessage({
      id: 'stale-old',
      role: 'assistant',
      content: 'old answer',
      timestamp: 1000,
    })

    store.loadHistory([makeDbMessage({
      message_id: 'h1',
      role: 'assistant',
      content: 'summary of old rows',
      created_at: '2026-08-14T12:00:00Z',
    })], 'conv-a')

    expect(store.messages.map((m) => m.id)).toEqual(['h1'])
  })

  it('loadHistory streaming branch drops compression-removed messages too', () => {
    // Mid-turn history reload (conversation switch / reconnect race) after
    // server-side compression: the compressed-away rows are gone from the DB
    // but still live in the local runtime — without the age guard they would
    // be re-appended after the summary row.
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.startThinking('conv-a') // turn is live → streaming branch
    store.addMessage({
      id: 'compressed-away',
      role: 'assistant',
      content: 'old answer',
      timestamp: 1000,
    })
    store.appendDelta('in-flight partial', undefined, 'conv-a')

    store.loadHistory([makeDbMessage({
      message_id: 'summary-1',
      role: 'assistant',
      content: 'summary of old rows',
      created_at: '2026-08-14T12:00:00Z',
    })], 'conv-a')

    expect(store.messages.map((m) => m.id)).toEqual(['summary-1'])
    expect(store.streamingContent).toBe('in-flight partial')
  })

  it('loadHistory streaming branch keeps an unconsumed injection older than the tail', () => {
    // The pending injection has no DB row; even if its local timestamp is
    // older than the newest history row (clock skew), it must survive.
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.startThinking('conv-a')
    store.addMessage({
      id: 'opt-pending',
      role: 'user',
      content: 'queued instruction',
      timestamp: 1000,
    })
    store.registerInjectedMessage('opt-pending', 'queued instruction', 'conv-a')

    store.loadHistory([makeDbMessage({
      message_id: 'h1',
      role: 'user',
      content: 'original question',
      created_at: '2026-08-14T12:00:00Z',
    })], 'conv-a')

    expect(store.messages.map((m) => m.id)).toEqual(['h1', 'opt-pending'])
  })

  it('loadHistory resurrects a draft newer than the last persisted message', () => {
    localStorage.setItem('agents-universe:draft:conv-a', JSON.stringify({
      activeToolCalls: [{ callId: 'c1', tool: 'shell', input: {}, status: 'running' }],
      streamingContent: 'interrupted text',
      streamingImages: [],
      streamingFiles: [],
      tasks: [],
      savedAt: Date.now(),
    }))
    const store = useConversationStore()
    store.startConversation('conv-a')

    store.loadHistory([makeDbMessage({
      message_id: 'h1',
      role: 'assistant',
      content: 'persisted reply',
      created_at: '2026-01-01T00:00:00Z',
    })], 'conv-a')

    // Draft is newer than the last message → the interrupted execution is
    // recovered as an error bubble.
    expect(store.messages.length).toBe(2)
    expect(store.messages[1].isError).toBe(true)
    expect(store.messages[1].id.startsWith('recovered-')).toBe(true)
    localStorage.removeItem('agents-universe:draft:conv-a')
  })

  it('loadHistory does not resurrect a draft older than the last message', () => {
    // The turn finished while offline: its output was persisted, so the
    // stale draft must not come back as a fake "interrupted" recovery note.
    localStorage.setItem('agents-universe:draft:conv-a', JSON.stringify({
      activeToolCalls: [{ callId: 'c1', tool: 'shell', input: {}, status: 'running' }],
      streamingContent: 'stale text',
      streamingImages: [],
      streamingFiles: [],
      tasks: [],
      savedAt: 1000,
    }))
    const store = useConversationStore()
    store.startConversation('conv-a')

    store.loadHistory([makeDbMessage({
      message_id: 'h1',
      role: 'assistant',
      content: 'finished while offline',
      created_at: '2026-08-14T12:00:00Z',
    })], 'conv-a')

    expect(store.messages.length).toBe(1)
    expect(store.messages[0].id).toBe('h1')
    localStorage.removeItem('agents-universe:draft:conv-a')
  })

  it('task-only streaming turn persists streamingByTask into the draft', () => {
    // Regression: workflow-driven agents stream per-task text via
    // appendDelta(delta, taskId) with no main-thread content and (between
    // tool calls) no active tool cards. The old _saveDraft gate checked only
    // activeToolCalls/streamingContent/images/files, so such a turn never
    // wrote a draft — its partial task text was unrecoverable on refresh.
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendDelta('partial task text', 't1', 'conv-a')

    const raw = localStorage.getItem('agents-universe:draft:conv-a')
    expect(raw).not.toBeNull()
    const draft = JSON.parse(raw!)
    expect(draft.streamingByTask).toEqual({ t1: 'partial task text' })
    expect(draft.streamingContent).toBe('')
    localStorage.removeItem('agents-universe:draft:conv-a')
  })

  it('restores a task-only draft (streamingByTask present, no tool calls)', () => {
    // Regression: the old _applyDraft gate bailed when activeToolCalls and
    // streamingContent were both empty, so a task-only draft was never
    // restored — TaskPlanCard lost every task's partial output on reload.
    localStorage.setItem('agents-universe:draft:conv-a', JSON.stringify({
      activeToolCalls: [],
      streamingContent: '',
      streamingByTask: { t1: 'partial task text', t2: 'more text' },
      streamingImages: [],
      streamingFiles: [],
      tasks: [],
      savedAt: Date.now(),
    }))
    const store = useConversationStore()
    store.startConversation('conv-a')

    store.loadHistory([makeDbMessage({
      message_id: 'h1',
      role: 'assistant',
      content: 'persisted reply',
      created_at: '2026-01-01T00:00:00Z',
    })], 'conv-a')

    expect(store.taskStreamingText('t1', 'conv-a')).toBe('partial task text')
    expect(store.taskStreamingText('t2', 'conv-a')).toBe('more text')
    // The interruption is still surfaced as a recovery note.
    expect(store.messages.some((m) => m.id.startsWith('recovered-'))).toBe(true)
    localStorage.removeItem('agents-universe:draft:conv-a')
  })

  it('does not restore an empty draft (no content anywhere)', () => {
    // The apply gate must still skip drafts with nothing to recover — an
    // empty storage entry must not fabricate a blank recovery bubble.
    localStorage.setItem('agents-universe:draft:conv-a', JSON.stringify({
      activeToolCalls: [],
      streamingContent: '',
      streamingImages: [],
      streamingFiles: [],
      tasks: [],
      savedAt: Date.now(),
    }))
    const store = useConversationStore()
    store.startConversation('conv-a')

    store.loadHistory([makeDbMessage({
      message_id: 'h1',
      role: 'assistant',
      content: 'persisted reply',
      created_at: '2026-01-01T00:00:00Z',
    })], 'conv-a')

    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].id).toBe('h1')
    localStorage.removeItem('agents-universe:draft:conv-a')
  })
})

describe('conversation store - durable last-run status', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
  })

  const failedRun = {
    run_id: 'r1',
    status: 'failed' as const,
    user_message_id: 'um-1',
    started_at: '2026-08-24T00:00:00Z',
    ended_at: '2026-08-24T00:00:01Z',
    error_message: 'boom',
    streaming_snapshot: 'partial text',
    tokens_used: null,
  }

  it('setLastRun stores the run for the active conversation', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.setLastRun(failedRun)
    expect(store.lastRun?.status).toBe('failed')
  })

  it('setLastRun with targetId stores into a not-yet-active runtime', () => {
    const store = useConversationStore()
    store.startConversation('conv-b')
    // A background conversation's run is fetched before its runtime exists —
    // setLastRun must create it, not throw.
    store.setLastRun(failedRun, 'conv-a')
    store.startConversation('conv-a')
    expect(store.lastRun?.run_id).toBe('r1')
  })

  it('startThinking clears the stale notice when a new turn begins', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.setLastRun(failedRun)
    store.startThinking('conv-a')
    expect(store.lastRun).toBeNull()
  })

  it('ignores a run snapshot that resolves during a live turn', () => {
    // getLatestRun is fetched on connect; its snapshot predates a turn the
    // user starts while the request is in flight. Storing it re-armed the
    // previous run's failure notice after the new turn finished.
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.startThinking('conv-a')
    store.setLastRun(failedRun)
    expect(store.lastRun).toBeNull()
  })

  it('clearLastRun nulls the run without touching other state', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.setLastRun(failedRun)
    store.addMessage({ id: '1', role: 'user', content: 'hi', timestamp: 1 })
    store.clearLastRun('conv-a')
    expect(store.lastRun).toBeNull()
    expect(store.messages).toHaveLength(1)
  })

  it('removeRuntime drops the stored run with the conversation', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.setLastRun(failedRun)
    store.removeRuntime('conv-a')
    store.startConversation('conv-a')
    expect(store.lastRun).toBeNull()
  })

  it('reset clears lastRun across runtimes', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.setLastRun(failedRun)
    store.reset()
    expect(store.lastRun).toBeNull()
  })
})

describe('mapDbTasks', () => {  it('maps error_message to the error field', () => {
    const tasks: DbTask[] = [{
      task_id: 't1',
      title: 'Task A',
      status: 'failed',
      error_message: 'LLM API error',
    }]
    const mapped = mapDbTasks(tasks)
    expect(mapped[0].error).toBe('LLM API error')
    expect(mapped[0].status).toBe('failed')
  })

  it('passes skipped status through from DB rows', () => {
    // The stale-task reconcile and cascade-skip persist `skipped` — the
    // sidebar must render a grey dash, not a red error, after reload.
    const tasks: DbTask[] = [{
      task_id: 't2',
      title: 'Task B',
      status: 'skipped',
      error_message: 'Skipped: dependency failed',
    }]
    const mapped = mapDbTasks(tasks)
    expect(mapped[0].status).toBe('skipped')
    expect(mapped[0].error).toBe('Skipped: dependency failed')
  })

  it('leaves error undefined when error_message is absent', () => {
    const tasks: DbTask[] = [{
      task_id: 't3',
      title: 'Task C',
      status: 'completed',
    }]
    const mapped = mapDbTasks(tasks)
    expect(mapped[0].error).toBeUndefined()
  })
})

describe('conversation store - thinking trace and turn phases', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
  })

  it('accumulates thinking deltas into the live block', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendThinkingDelta('let me ', 'conv-a')
    store.appendThinkingDelta('think', 'conv-a')

    expect(store.streamingThinking).toBe('let me think')
    expect(store.thinkingOpen).toBe(true)
    expect(store.isStreaming).toBe(true)
    // Content channel stays untouched — thinking never bleeds into text.
    expect(store.streamingContent).toBe('')
  })

  it('endThinking collapses the block but keeps the buffer', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendThinkingDelta('deep dive', 'conv-a')
    store.endThinking('conv-a')

    expect(store.thinkingOpen).toBe(false)
    expect(store.streamingThinking).toBe('deep dive')
  })

  it('a content delta closes the live block (racing thinking_end)', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendThinkingDelta('trace ', 'conv-a')
    store.appendDelta('answer', undefined, 'conv-a')

    expect(store.thinkingOpen).toBe(false)
    // The trace survives for the end-of-turn snapshot.
    expect(store.streamingThinking).toBe('trace ')
  })

  it('pushStreamingMessage snapshots thinking and clears the buffer', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendThinkingDelta('deep ', 'conv-a')
    store.appendDelta('final answer', undefined, 'conv-a')
    store.pushStreamingMessage('assistant-1', undefined, false, 'conv-a')

    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].thinking).toBe('deep ')
    expect(store.messages[0].content).toBe('final answer')
    expect(store.streamingThinking).toBe('')
    expect(store.thinkingOpen).toBe(false)
  })

  it('a thinking-only turn still pushes a snapshot (not an empty drop)', () => {
    // Regression: the empty-snapshot gate once keyed off text/tools only, so
    // a model that produced reasoning but no answer left nothing in history.
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendThinkingDelta('thought with no answer', 'conv-a')
    store.pushStreamingMessage('assistant-2', undefined, false, 'conv-a')

    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].thinking).toBe('thought with no answer')
    expect(store.streamingThinking).toBe('')
  })

  it('loadHistory maps persisted thinking onto messages', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.loadHistory([
      makeDbMessage({ message_id: 'a1', role: 'assistant', content: 'ok', thinking: 'trace from server' }),
      makeDbMessage({ message_id: 'a2', role: 'assistant', content: 'plain', thinking: null }),
    ], 'conv-a')

    expect(store.messages.find((m) => m.id === 'a1')?.thinking).toBe('trace from server')
    expect(store.messages.find((m) => m.id === 'a2')?.thinking).toBeUndefined()
  })

  it('thinking deltas persist into the draft for refresh recovery', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendThinkingDelta('partial think', 'conv-a')

    const raw = localStorage.getItem('agents-universe:draft:conv-a')
    expect(raw).not.toBeNull()
    expect(JSON.parse(raw!).streamingThinking).toBe('partial think')
    localStorage.removeItem('agents-universe:draft:conv-a')
  })

  it('recovers a thinking-only draft as a recovery message', () => {
    // The server persists thinking only at stream_end — a refresh mid-think
    // would lose the trace without the draft carrying it.
    localStorage.setItem('agents-universe:draft:conv-a', JSON.stringify({
      activeToolCalls: [],
      streamingContent: '',
      streamingThinking: 'interrupted think',
      streamingImages: [],
      streamingFiles: [],
      tasks: [],
      savedAt: Date.now(),
    }))
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.loadHistory([makeDbMessage({
      message_id: 'h1',
      role: 'assistant',
      content: 'persisted reply',
      created_at: '2026-01-01T00:00:00Z',
    })], 'conv-a')

    const recovered = store.messages.find((m) => m.id.startsWith('recovered-'))
    expect(recovered).toBeDefined()
    expect(recovered!.thinking).toBe('interrupted think')
    localStorage.removeItem('agents-universe:draft:conv-a')
  })

  it('setTurnStatus records the phase and arms liveness', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    // waiting_model arrives before any delta — without arming here the panel
    // shows nothing during a long TTFT.
    store.setTurnStatus('waiting_model', undefined, 'conv-a')

    expect(store.turnPhase).toBe('waiting_model')
    expect(store.turnPhaseTool).toBeNull()
    expect(store.isStreaming).toBe(true)
    expect(store.turnPhaseAt).toBeGreaterThan(0)

    store.setTurnStatus('running_tool', { tool: 'shell', callId: 'c1' }, 'conv-a')
    expect(store.turnPhase).toBe('running_tool')
    expect(store.turnPhaseTool).toBe('shell')
  })

  it('a heartbeat refreshes the freshness clock without touching the phase', () => {
    const store = useConversationStore()
    const nowSpy = vi.spyOn(Date, 'now').mockReturnValue(1000)
    try {
      store.startConversation('conv-a')
      store.appendThinkingDelta('trace', 'conv-a')
      store.setTurnStatus('thinking', undefined, 'conv-a')
      expect(store.turnPhaseAt).toBe(1000)

      nowSpy.mockReturnValue(6000)
      store.setTurnStatus('thinking', { heartbeat: true }, 'conv-a')

      expect(store.turnPhaseAt).toBe(6000)
      // Heartbeats re-send the unchanged phase — they must not clobber a
      // phase that a fresher live frame already advanced.
      expect(store.turnPhase).toBe('thinking')
    } finally {
      nowSpy.mockRestore()
    }
  })

  it('a heartbeat after the turn wound down is ignored', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.setTurnStatus('thinking', { heartbeat: true }, 'conv-a')

    expect(store.turnPhase).toBeNull()
    expect(store.turnPhaseAt).toBe(0)
    expect(store.isStreaming).toBe(false)
  })

  it('clearTurnStatus and stopStreaming reset the phase fields', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendThinkingDelta('trace', 'conv-a')
    store.setTurnStatus('compressing', undefined, 'conv-a')

    store.clearTurnStatus('conv-a')
    expect(store.turnPhase).toBeNull()
    expect(store.turnPhaseTool).toBeNull()
    expect(store.turnPhaseAt).toBe(0)

    store.setTurnStatus('degrading', undefined, 'conv-a')
    store.stopStreaming('conv-a')
    expect(store.turnPhase).toBeNull()
    expect(store.streamingThinking).toBe('')
    expect(store.thinkingOpen).toBe(false)
    expect(store.isStreaming).toBe(false)
  })

  it('applySync adopts the server thinking only when the local buffer is empty', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.applySync('conv-a', {
      streamingContent: '',
      toolCalls: [],
      thinking: 'server trace',
      phase: 'running_tool',
    })

    expect(store.streamingThinking).toBe('server trace')
    expect(store.turnPhase).toBe('running_tool')
    expect(store.isStreaming).toBe(true)

    // Local deltas that arrived between connect and sync win.
    store.applySync('conv-a', {
      streamingContent: '',
      toolCalls: [],
      thinking: 'older server trace',
      phase: null,
    })
    expect(store.streamingThinking).toBe('server trace')
  })

  it('applySync phase alone must not arm the streaming flag', () => {
    // A phase can arrive with an empty snapshot (sync raced the very start
    // of the turn) — arming on it alone would strand the conversation in
    // "running" if nothing follows.
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.applySync('conv-a', {
      streamingContent: '',
      toolCalls: [],
      phase: 'compressing',
    })

    expect(store.turnPhase).toBe('compressing')
    expect(store.isStreaming).toBe(false)
  })
})

describe('setContextOccupancy', () => {
  it('stores occupancy on the active runtime', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.setContextOccupancy(18_400, 200_000)
    expect(store.contextTokens).toBe(18_400)
    expect(store.contextWindow).toBe(200_000)
  })

  it('with targetId isolates occupancy per runtime', () => {
    const store = useConversationStore()
    store.startConversation('conv-b')
    // Restore path writes a background conversation's figures before its
    // runtime is activated — setContextOccupancy must create it.
    store.setContextOccupancy(9_000, 128_000, 'conv-a')
    expect(store.contextTokens).toBe(0)
    store.startConversation('conv-a')
    expect(store.contextTokens).toBe(9_000)
    expect(store.contextWindow).toBe(128_000)
    // Switching back must not leak conv-a's occupancy.
    store.startConversation('conv-b')
    expect(store.contextTokens).toBe(0)
    expect(store.contextWindow).toBeNull()
  })

  it('accepts a null window (meter falls back to tokenBudget)', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.setContextOccupancy(0, null)
    expect(store.contextTokens).toBe(0)
    expect(store.contextWindow).toBeNull()
  })
})

describe('loadHistory injection dedup vs straggler re-append', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
  })

  it('an exact-timestamp dedup drop is not re-added by the straggler loop', () => {
    // The optimistic copy's timestamp can tie its persisted row's (same ms).
    // The dedup drops the copy, but the "keep stragglers at-or-after the
    // history tail" loop then re-added the very duplicate the filter had
    // just removed — the message showed twice after every reload.
    const store = useConversationStore()
    store.startConversation('conv-a')
    const tied = Date.parse('2026-08-25T12:00:00.000Z')
    store.addMessage({ id: 'opt-inj', role: 'user', content: 'ok', timestamp: tied })
    store.registerInjectedMessage('opt-inj', 'ok', 'conv-a')

    store.loadHistory([makeDbMessage({
      message_id: 'srv-1',
      role: 'user',
      content: 'ok',
      created_at: '2026-08-25T12:00:00.000Z',
    })], 'conv-a')

    expect(store.messages.map((m) => m.id)).toEqual(['srv-1'])
    expect(store.pendingInjected).toEqual([])
  })
})

describe('conversation store - image/file streaming draft persistence', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    // Same isolation as the runtime describe: without a fresh store the
    // previous test's conv-a messages make loadHistory's hadLocal gate skip
    // the draft recovery entirely.
    localStorage.clear()
  })

  it('addStreamingImages saves a draft immediately (image-only turn)', () => {
    // The only later _saveDraft triggers are text deltas and tool events —
    // a refresh in the gap after image_output, before the model's next
    // token, left the draft without the image while the server had no
    // stream_end either: the picture vanished on reload.
    localStorage.removeItem('agents-universe:draft:conv-a')
    const store = useConversationStore()
    store.startConversation('conv-a')

    store.addStreamingImages(
      [{ id: 'img-1', url: '/api/media/p/c/x.png', alt: 'generated' }],
      'conv-a',
    )

    const raw = localStorage.getItem('agents-universe:draft:conv-a')
    expect(raw).not.toBeNull()
    expect(JSON.parse(raw!).streamingImages).toHaveLength(1)

    // And the saved draft restores into a recovery bubble.
    store.loadHistory([makeDbMessage({
      message_id: 'h1',
      role: 'assistant',
      content: 'persisted reply',
      created_at: '2026-01-01T00:00:00Z',
    })], 'conv-a')
    const recovered = store.messages.find((m) => m.id.startsWith('recovered-'))
    expect(recovered).toBeDefined()
    expect(recovered!.images).toHaveLength(1)
    expect(recovered!.images![0].id).toBe('img-1')
    localStorage.removeItem('agents-universe:draft:conv-a')
  })

  it('restores an image-only draft without the streamingByTask key', () => {
    // Saves before the task-streaming fix never wrote streamingByTask; the
    // apply gate must see images itself instead of riding on that key's
    // accidental {} truthiness — otherwise legacy image-only drafts are
    // silently dropped (the images were never persisted server-side).
    localStorage.setItem('agents-universe:draft:conv-a', JSON.stringify({
      activeToolCalls: [],
      streamingContent: '',
      streamingImages: [{ id: 'img-9', url: '/api/media/p/c/y.png', alt: 'gen' }],
      streamingFiles: [],
      tasks: [],
      savedAt: Date.now(),
    }))
    const store = useConversationStore()
    store.startConversation('conv-a')

    store.loadHistory([makeDbMessage({
      message_id: 'h1',
      role: 'assistant',
      content: 'persisted reply',
      created_at: '2026-01-01T00:00:00Z',
    })], 'conv-a')

    const recovered = store.messages.find((m) => m.id.startsWith('recovered-'))
    expect(recovered).toBeDefined()
    expect(recovered!.images).toHaveLength(1)
    expect(recovered!.images![0].id).toBe('img-9')
    localStorage.removeItem('agents-universe:draft:conv-a')
  })
})
