import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { ref } from 'vue'
import { flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { useConversationStore } from '@/stores/conversation'
import { i18n } from '@/i18n'
import { closeAllConnections, closeConnection, useWebSocket, _failedConversations, MAX_RETRIES, MAX_CONNECTIONS, STABLE_RESET_MS } from './useWebSocket'
import { redirectToLogin } from '@/api/client'

const conversationsApi = vi.hoisted(() => ({
  getMessages: vi.fn(),
  getTasks: vi.fn(),
  getLatestRun: vi.fn(),
}))
vi.mock('@/api/conversations', () => ({ conversationsApi }))

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return { ...actual, redirectToLogin: vi.fn() }
})

/**
 * Drive the real onmessage → _dispatch path with a stubbed WebSocket.
 * The watcher is immediate, so mounting with a conversation id synchronously
 * creates the connection and registers the fake instance.
 */
class FakeWebSocket {
  static OPEN = 1
  readyState: number = 0
  onopen: ((e: Event) => void) | null = null
  onclose: ((e: Event) => void) | null = null
  onerror: ((e: Event) => void) | null = null
  onmessage: ((e: MessageEvent) => void) | null = null
  send(_data: string) {}
  close() { this.readyState = 3 }
  constructor() { instances.push(this) }
}

let instances: FakeWebSocket[] = []

function fire(ws: FakeWebSocket, payload: unknown) {
  ws.onmessage!({ data: JSON.stringify(payload) } as MessageEvent)
}

function mount(convId: string) {
  const s = ref(convId)
  const api = useWebSocket(s)
  return { ws: instances[instances.length - 1], ...api }
}

describe('useWebSocket image/file output payload guards', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    setActivePinia(createPinia())
    localStorage.clear()
    instances = []
    vi.stubGlobal('WebSocket', FakeWebSocket)
    conversationsApi.getMessages.mockResolvedValue([])
    conversationsApi.getTasks.mockResolvedValue([])
    conversationsApi.getLatestRun.mockResolvedValue(null)
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('malformed image/file payloads do not crash or pollute the store', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    const { ws } = mount('conv-a')

    // Missing keys, explicit null, and non-array values must all be skipped
    // — the old code passed undefined straight into push(...images).
    fire(ws, { type: 'image_output' })
    fire(ws, { type: 'image_output', images: null })
    fire(ws, { type: 'image_output', images: 'not-an-array' })
    fire(ws, { type: 'file_output' })
    fire(ws, { type: 'file_output', files: null })

    expect(store.streamingImages).toHaveLength(0)
    // pushStreamingMessage skips empty snapshots entirely — append a draft so
    // the snapshot proceeds and we can assert nothing leaked into it.
    store.appendDelta('draft', undefined, 'conv-a')
    store.pushStreamingMessage('assistant-malformed', undefined, false, 'conv-a')
    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].images).toBeUndefined()
    expect(store.messages[0].attachments).toBeUndefined()
  })

  it('closeConnection purges a conversation\'s failed tombstone', () => {
    const store = useConversationStore()
    store.startConversation('conv-fail-a')
    const { ws } = mount('conv-fail-a')

    // Drive the failure path to exhaustion: the fake socket never opens
    // (readyState stays 0), so each retry closes with onclose firing;
    // _scheduleRetry re-arms _open and the give-up branch marks the id
    // failed after MAX_RETRIES. Advance timers to run the retry ladder.
    for (let i = 0; i < 5; i++) {
      ws.onclose!({} as CloseEvent)
      vi.advanceTimersByTime(10_000)
    }

    expect(_failedConversations.has('conv-fail-a')).toBe(true)

    // Deleting the conversation calls closeConnection — without the fix the
    // tombstone survives forever (the set grows one entry per deleted
    // conversation).
    closeConnection('conv-fail-a')
    expect(_failedConversations.has('conv-fail-a')).toBe(false)
  })

  it('keeps retrying after the fast ladder is exhausted', () => {
    // Regression: the ladder used to stop at MAX_RETRIES and delete the
    // entry. connect() is only reachable from the conversationId watch, so a
    // lingering outage (reverse-proxy restart, sleep, captive portal) left
    // the conversation permanently dead and every send failed with
    // "WebSocket 未连接" until the user switched away and back.
    useConversationStore().startConversation('conv-slow')
    mount('conv-slow')

    // Persistent outage: every attempt fails outright, for 8 rounds — well
    // past the 1s/2s/4s fast phase, deep into the 8s/15s/30s slow one.
    const OUTAGE_ROUNDS = 8
    for (let i = 0; i < OUTAGE_ROUNDS; i++) {
      instances[instances.length - 1].onclose!({} as CloseEvent)
      vi.advanceTimersByTime(60_000)
    }

    // One initial attempt plus one per round. The old code stopped at
    // MAX_RETRIES, so anything beyond that proves the ladder no longer
    // terminates.
    expect(instances.length).toBe(1 + OUTAGE_ROUNDS)
    expect(instances.length).toBeGreaterThan(1 + MAX_RETRIES)
  })

  it('reconnect() forces a fresh attempt while degraded', () => {
    useConversationStore().startConversation('conv-manual')
    const { ws, reconnect, status } = mount('conv-manual')
    for (let i = 0; i < 4; i++) {
      ws.onclose!({} as CloseEvent)
      vi.advanceTimersByTime(10_000)
    }
    expect(status.value).toBe('failed')

    const openedBefore = instances.length
    expect(reconnect()).toBe(true)
    expect(instances.length).toBe(openedBefore + 1)
    // Back to a fresh ladder, so the banner stops claiming a lost connection.
    expect(status.value).toBe('connecting')
  })

  it('status follows a replaced connection entry, not the orphaned ref', () => {
    // Regression: _connections is a plain Map, so the status computed tracked
    // only the statusRef read at evaluation time. A non-degraded replacement
    // (tab refocus kicking connect() during fast backoff) swapped in a fresh
    // entry with a new ref — the new socket opened 'connected' but the banner
    // kept reading the orphaned 'disconnected' until a conversation switch.
    useConversationStore().startConversation('conv-swap')
    const { ws, reconnect, status } = mount('conv-swap')

    ws.onclose!({} as CloseEvent)
    expect(status.value).toBe('connecting') // fast-backoff retry pending

    expect(reconnect()).toBe(true)
    const fresh = instances[instances.length - 1]
    fresh.onopen!(new Event('open'))
    expect(status.value).toBe('connected')
  })

  it('closeAllConnections clears every failed tombstone', () => {
    const store = useConversationStore()
    store.startConversation('conv-fail-b')
    const { ws } = mount('conv-fail-b')
    for (let i = 0; i < 5; i++) {
      ws.onclose!({} as CloseEvent)
      vi.advanceTimersByTime(10_000)
    }

    expect(_failedConversations.has('conv-fail-b')).toBe(true)

    // A project/agent switch closes all connections — tombstones must not
    // survive across contexts.
    closeAllConnections()
    expect(_failedConversations.size).toBe(0)
  })

  it('reloads persisted history on conversation_updated', async () => {
    // Scheduled-task delivery writes a message server-side with no stream
    // events; the socket only gets this nudge, so history must be re-fetched.
    const store = useConversationStore()
    store.startConversation('conv-sched')
    const { ws } = mount('conv-sched')

    fire(ws, { type: 'conversation_updated' })
    await flushPromises()

    expect(conversationsApi.getMessages).toHaveBeenCalledWith('conv-sched')
  })

  it('well-formed payloads still dispatch into the runtime', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    const { ws } = mount('conv-a')

    fire(ws, {
      type: 'image_output',
      images: [{ id: 'i1', url: '/api/media/p/c/shot.png', alt: 'shot' }],
    })
    fire(ws, {
      type: 'file_output',
      files: [{
        id: 'f1',
        url: '/api/media/p/c/data.json',
        name: 'data.json',
        media_type: 'application/json',
        size: 2,
      }],
    })

    expect(store.streamingImages).toHaveLength(1)
    store.pushStreamingMessage('assistant-ok', undefined, false, 'conv-a')
    expect(store.messages[0].images).toHaveLength(1)
    expect(store.messages[0].attachments).toHaveLength(1)
  })
})

describe('useWebSocket thinking and turn_status dispatch', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    setActivePinia(createPinia())
    localStorage.clear()
    instances = []
    vi.stubGlobal('WebSocket', FakeWebSocket)
    conversationsApi.getMessages.mockResolvedValue([])
    conversationsApi.getTasks.mockResolvedValue([])
    conversationsApi.getLatestRun.mockResolvedValue(null)
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('routes thinking_delta/thinking_end into the live block', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    const { ws } = mount('conv-a')

    fire(ws, { type: 'thinking_delta', delta: 'let me ', message_id: 'm1' })
    fire(ws, { type: 'thinking_delta', delta: 'think', message_id: 'm1' })
    expect(store.streamingThinking).toBe('let me think')
    expect(store.thinkingOpen).toBe(true)

    fire(ws, { type: 'thinking_end', message_id: 'm1' })
    expect(store.thinkingOpen).toBe(false)
    expect(store.streamingThinking).toBe('let me think')
  })

  it('turn_status arms the phase; heartbeats cannot clobber or resurrect it', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    const { ws } = mount('conv-a')

    fire(ws, { type: 'turn_status', phase: 'waiting_model' })
    expect(store.turnPhase).toBe('waiting_model')
    expect(store.isStreaming).toBe(true)

    // A heartbeat re-sends a (possibly stale) phase — it must only refresh
    // the freshness clock, never overwrite the fresher live frame.
    fire(ws, { type: 'turn_status', phase: 'thinking', heartbeat: true })
    expect(store.turnPhase).toBe('waiting_model')
    expect(store.turnPhaseAt).toBeGreaterThan(0)

    // After the turn wound down, a straggler heartbeat is a no-op.
    store.stopStreaming('conv-a')
    fire(ws, { type: 'turn_status', phase: 'thinking', heartbeat: true })
    expect(store.turnPhase).toBeNull()
    expect(store.isStreaming).toBe(false)
  })

  it('sync replays the streaming thinking and phase', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    const { ws } = mount('conv-a')

    fire(ws, {
      type: 'sync',
      streaming_text: '',
      thinking: 'replayed trace',
      phase: 'running_tool',
      tool_calls: [],
      prompts: [],
    })

    expect(store.streamingThinking).toBe('replayed trace')
    expect(store.turnPhase).toBe('running_tool')
    expect(store.isStreaming).toBe(true)
  })
})

describe('token_update context occupancy', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    setActivePinia(createPinia())
    localStorage.clear()
    instances = []
    vi.stubGlobal('WebSocket', FakeWebSocket)
    conversationsApi.getMessages.mockResolvedValue([])
    conversationsApi.getTasks.mockResolvedValue([])
    conversationsApi.getLatestRun.mockResolvedValue(null)
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('sets occupancy when the payload carries context fields', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    const { ws } = mount('conv-a')

    fire(ws, {
      type: 'token_update',
      used: 120_000,
      budget: 128_000,
      context_tokens: 18_400,
      context_window: 200_000,
    })

    expect(store.tokensUsed).toBe(120_000)
    expect(store.contextTokens).toBe(18_400)
    expect(store.contextWindow).toBe(200_000)
  })

  it('legacy payload without context fields leaves occupancy untouched', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.setContextOccupancy(5_000, 100_000)
    const { ws } = mount('conv-a')

    fire(ws, { type: 'token_update', used: 42_000, budget: 128_000 })

    // Billing still updates; the meter keeps its last known occupancy.
    expect(store.tokensUsed).toBe(42_000)
    expect(store.contextTokens).toBe(5_000)
    expect(store.contextWindow).toBe(100_000)
  })

  it('routes occupancy to a background conversation via convId', () => {
    const store = useConversationStore()
    store.startConversation('conv-b')
    // Background connection: the socket's convId (not the message body)
    // decides which runtime receives the figures.
    const { ws } = mount('conv-a')

    fire(ws, {
      type: 'token_update',
      used: 1_000,
      budget: 128_000,
      context_tokens: 700,
      context_window: 64_000,
    })

    expect(store.contextTokens).toBe(0)
    store.startConversation('conv-a')
    expect(store.contextTokens).toBe(700)
    expect(store.contextWindow).toBe(64_000)
  })
})

describe('turn_token_usage dispatch', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    setActivePinia(createPinia())
    localStorage.clear()
    instances = []
    vi.stubGlobal('WebSocket', FakeWebSocket)
    conversationsApi.getMessages.mockResolvedValue([])
    conversationsApi.getTasks.mockResolvedValue([])
    conversationsApi.getLatestRun.mockResolvedValue(null)
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('badges the message stream_end finalized with the turn cost', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendDelta('answer', undefined, 'conv-a')
    store.pushStreamingMessage('m-final', undefined, false, 'conv-a')
    const { ws } = mount('conv-a')

    fire(ws, { type: 'turn_token_usage', message_id: 'm-final', token_count: 42 })

    expect(store.messages[0].tokenCount).toBe(42)
  })

  it('ignores a null message_id (turn left no row)', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendDelta('answer', undefined, 'conv-a')
    store.pushStreamingMessage('m-final', undefined, false, 'conv-a')
    const { ws } = mount('conv-a')

    fire(ws, { type: 'turn_token_usage', message_id: null, token_count: 42 })

    expect(store.messages[0].tokenCount).toBeUndefined()
  })

  it('routes to a background conversation via convId', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.appendDelta('background answer', undefined, 'conv-a')
    store.pushStreamingMessage('m-bg', undefined, false, 'conv-a')
    store.startConversation('conv-b')
    const { ws } = mount('conv-a')

    fire(ws, { type: 'turn_token_usage', message_id: 'm-bg', token_count: 7 })

    // B is active — B must not receive the badge.
    expect(store.messages).toHaveLength(0)
    store.startConversation('conv-a')
    expect(store.messages[0].tokenCount).toBe(7)
  })
})

describe('useWebSocket error frame settlement', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    setActivePinia(createPinia())
    localStorage.clear()
    instances = []
    vi.stubGlobal('WebSocket', FakeWebSocket)
    conversationsApi.getMessages.mockResolvedValue([])
    conversationsApi.getTasks.mockResolvedValue([])
    conversationsApi.getLatestRun.mockResolvedValue(null)
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('turn-alive errors keep streaming state and only add the bubble', () => {
    // handlers.py answers stale/duplicate requests (no pending prompt, no
    // active session, access recheck) WHILE THE TURN KEEPS RUNNING —
    // clearing streaming state here wiped the live turn's content and
    // stopped the Stop button while the agent was still producing output.
    const store = useConversationStore()
    store.startConversation('conv-a')
    const { ws } = mount('conv-a')
    fire(ws, { type: 'stream_delta', delta: 'partial answer' })

    fire(ws, { type: 'error', message: 'No pending prompt for that prompt_id' })

    expect(store.streamingContent).toBe('partial answer')
    expect(store.isStreaming).toBe(true)
    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].isError).toBe(true)
    expect(store.messages[0].content).toContain('No pending prompt')
  })

  it('terminal errors still settle the turn', () => {
    // Early turn-death errors (agent_turn._send_turn_error: validation
    // failures before the session starts) flag `terminal` — nothing will
    // ever stream again, so the runtime must wind down or the Stop button
    // spins forever and pending injections stay stuck.
    const store = useConversationStore()
    store.startConversation('conv-a')
    const { ws } = mount('conv-a')
    fire(ws, { type: 'stream_delta', delta: 'partial' })

    fire(ws, { type: 'error', message: 'No model configured.', terminal: true })

    expect(store.isStreaming).toBe(false)
    expect(store.streamingContent).toBe('')
    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].isError).toBe(true)
  })

  it('terminal errors settle pending injections with a localized notice', () => {
    // The settle reason must come from the locale: en-US users saw the
    // hard-coded Chinese notice on every terminal turn-death error.
    const store = useConversationStore()
    store.startConversation('conv-a')
    store.addMessage({ id: 'opt-1', role: 'user', content: 'queued while running', timestamp: Date.now() })
    store.registerInjectedMessage('opt-1', 'queued while running', 'conv-a')
    const { ws } = mount('conv-a')

    fire(ws, { type: 'error', message: 'No model configured.', terminal: true })

    const injected = store.messages.find((m) => m.id === 'opt-1')
    expect(injected?.content).toContain(i18n.global.t('conversationStore.injectNotProcessed'))
  })

  it('errors carrying stream_message_id settle and dedupe the paired stream_end', () => {
    // Mid-turn failures (agent_turn run_turn crash path) send an error with
    // stream_message_id immediately followed by a stream_end for the same
    // id — the settlement must happen on the error, and the stream_end must
    // not push a second bubble for the same message.
    const store = useConversationStore()
    store.startConversation('conv-a')
    const { ws } = mount('conv-a')
    fire(ws, { type: 'stream_delta', delta: 'partial' })

    fire(ws, { type: 'error', message: 'Provider exploded.', stream_message_id: 'e1' })
    expect(store.isStreaming).toBe(false)
    expect(store.messages).toHaveLength(1)

    fire(ws, { type: 'stream_end', message_id: 'e1' })
    expect(store.messages).toHaveLength(1)
  })
})

describe('useWebSocket context_exceeded affordance', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    setActivePinia(createPinia())
    localStorage.clear()
    instances = []
    vi.stubGlobal('WebSocket', FakeWebSocket)
    conversationsApi.getMessages.mockResolvedValue([])
    conversationsApi.getTasks.mockResolvedValue([])
    conversationsApi.getLatestRun.mockResolvedValue(null)
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('bubbles the actionable hint after the paired stream_end', () => {
    // context_exceeded arrives BEFORE stream_end — the stash must not
    // settle streaming (that would swallow the stream_end and strand
    // isStreaming), and the bubble must land AFTER the partial snapshot.
    const store = useConversationStore()
    store.startConversation('conv-a')
    const { ws } = mount('conv-a')
    fire(ws, { type: 'stream_delta', delta: 'partial reply' })

    fire(ws, { type: 'context_exceeded', message_id: 'm1', config_id: 'cfg-1' })
    // Event alone: no bubble, streaming untouched.
    expect(store.messages).toHaveLength(0)
    expect(store.isStreaming).toBe(true)

    fire(ws, { type: 'stream_end', message_id: 'm1', stop_reason: 'context_exceeded' })

    expect(store.isStreaming).toBe(false)
    expect(store.messages).toHaveLength(2)
    // First: the partial-content snapshot.
    expect(store.messages[0].content).toBe('partial reply')
    expect(store.messages[0].isError).toBeFalsy()
    // Then: the actionable error bubble.
    const bubble = store.messages[1]
    expect(bubble.isError).toBe(true)
    expect(bubble.action).toBe('open_context_settings')
    expect(bubble.actionConfigId).toBe('cfg-1')
    expect(bubble.content).toBe(i18n.global.t('errors.CONTEXT_EXCEEDED'))
  })

  it('falls back to the stop_reason when the event frame is lost', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    const { ws } = mount('conv-a')

    fire(ws, { type: 'stream_end', message_id: 'm2', stop_reason: 'context_exceeded' })

    expect(store.isStreaming).toBe(false)
    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].isError).toBe(true)
    expect(store.messages[0].action).toBe('open_context_settings')
    // No event frame → no config id; the button falls back to the store.
    expect(store.messages[0].actionConfigId).toBeUndefined()
  })

  it('task stream_end with context stop reason does not bubble', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    const { ws } = mount('conv-a')

    fire(ws, { type: 'stream_end', message_id: 'm3', task_id: 't1', stop_reason: 'context_exceeded' })

    expect(store.messages).toHaveLength(0)
  })
})

describe('useWebSocket connection-cap eviction', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    setActivePinia(createPinia())
    // _connections is module state: earlier suites leave entries behind, and
    // the cap/lifecycle-kick assertions below count every live connection.
    closeAllConnections()
    localStorage.clear()
    instances = []
    vi.stubGlobal('WebSocket', FakeWebSocket)
    conversationsApi.getMessages.mockResolvedValue([])
    conversationsApi.getTasks.mockResolvedValue([])
    conversationsApi.getLatestRun.mockResolvedValue(null)
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('reconnecting an existing entry never evicts a healthy connection', () => {
    // The lifecycle kick reconnects every tracked id. A background socket in
    // backoff already owns a slot, so replacing it needs no capacity — the
    // cap check used to evict an unrelated idle OPEN connection instead,
    // stranding the conversation the user was actually reading.
    const store = useConversationStore()
    store.startConversation('conv-idle')
    const idle = mount('conv-idle')
    idle.ws.readyState = WebSocket.OPEN
    idle.ws.onopen!(new Event('open'))

    for (let i = 0; i < MAX_CONNECTIONS - 2; i++) {
      const id = `conv-busy-${i}`
      store.startConversation(id)
      const busy = mount(id)
      busy.ws.readyState = WebSocket.OPEN
      busy.ws.onopen!(new Event('open'))
      store.startThinking(id)
    }

    store.startConversation('conv-retry')
    const retry = mount('conv-retry')
    retry.ws.onclose!({} as CloseEvent) // keeps its slot while backing off
    expect(retry.status.value).toBe('connecting')

    const idleSocket = idle.ws
    window.dispatchEvent(new Event('focus'))

    // The retry re-opened (a new socket), and the healthy idle connection
    // survived.
    expect(instances).toHaveLength(MAX_CONNECTIONS + 1)
    expect(idleSocket.readyState).toBe(WebSocket.OPEN)
    expect(idle.status.value).toBe('connected')
  })

  it('a lifecycle kick never opens sockets for parked waiters', () => {
    // Parked waiters (capacity full, ws === null) hold NO slot. The lifecycle
    // kick re-runs connect() for every tracked id; treating a parked entry
    // like an active one skipped the cap check and opened a socket for it on
    // top of MAX_CONNECTIONS live ones.
    const store = useConversationStore()
    for (let i = 0; i < MAX_CONNECTIONS; i++) {
      const id = `conv-live-${i}`
      store.startConversation(id)
      const { ws } = mount(id)
      ws.readyState = WebSocket.OPEN
      ws.onopen!(new Event('open'))
      store.startThinking(id) // streaming → not evictable
    }

    store.startConversation('conv-parked')
    const parked = mount('conv-parked')
    expect(parked.status.value).toBe('connecting')
    const before = instances.length

    window.dispatchEvent(new Event('focus'))

    expect(instances).toHaveLength(before)
    expect(parked.status.value).toBe('connecting')
  })

  it('a parked waiter is never evicted to free a slot', () => {
    // Fill every slot with OPEN sockets whose conversations are streaming,
    // then park two waiters. The first waiter's slot-free timer must not
    // evict the second waiter: _cleanupConnection clears its retry timer and
    // deletes the entry, and nothing re-arms a connection for an id no
    // longer in the map — the visible conversation would show "disconnected"
    // until the user switched away and back.
    const store = useConversationStore()
    for (let i = 0; i < MAX_CONNECTIONS; i++) {
      const id = `conv-busy-${i}`
      store.startConversation(id)
      const { ws } = mount(id)
      ws.readyState = WebSocket.OPEN
      ws.onopen!(new Event('open'))
      store.startThinking(id) // mark streaming → not evictable
    }

    store.startConversation('conv-wait-a')
    const a = mount('conv-wait-a')
    store.startConversation('conv-wait-b')
    const b = mount('conv-wait-b')
    // Both parked: no socket yet, retryWhenFull armed.
    expect(a.status.value).toBe('connecting')
    expect(b.status.value).toBe('connecting')

    // A's 5s slot-free tick fires: every real socket is streaming, and B is
    // a waiter — nothing may be evicted.
    vi.advanceTimersByTime(5_000)
    expect(a.status.value).toBe('connecting')
    expect(b.status.value).toBe('connecting')
  })

  it('soft-evicts a background idle socket, never the foreground, and the victim self-heals', () => {
    // With the foreground conversation idle in the oldest slot, connecting a
    // 6th conversation must evict a BACKGROUND idle socket — downgraded to a
    // parked waiter that keeps its map entry (the old code hard-deleted the
    // entry, stranding that conversation on "Connecting…" forever, since
    // nothing re-arms an id that left the map) — and must never touch the
    // on-screen conversation.
    const store = useConversationStore()
    const slots: Array<ReturnType<typeof mount>> = []
    for (let i = 0; i < MAX_CONNECTIONS; i++) {
      const id = `conv-${i}`
      store.startConversation(id)
      const s = mount(id)
      s.ws.readyState = WebSocket.OPEN
      s.ws.onopen!(new Event('open'))
      slots.push(s)
    }
    store.startConversation('conv-0') // user is looking at the oldest entry

    // No startConversation for the 6th: the foreground must stay conv-0.
    slots.push(mount('conv-6'))

    // A background idle socket (conv-1, second in map order) was parked:
    // its socket closed but its entry — and status ref — survived.
    expect(slots[0].status.value).toBe('connected') // foreground untouched
    expect(slots[0].ws.readyState).toBe(WebSocket.OPEN)
    expect(slots[1].status.value).toBe('connecting') // victim parked
    expect(slots[1].ws.readyState).toBe(3) // _closeSocket ran; entry kept
    expect(slots[MAX_CONNECTIONS].status.value).toBe('connecting') // conv-6 socket opened

    // A slot frees up (conv-4 leaves): the parked victim's poll reopens it.
    closeConnection('conv-4')
    vi.advanceTimersByTime(5_000)
    const healed = instances[instances.length - 1]
    expect(healed.readyState).toBe(0) // fresh socket, still CONNECTING
    healed.readyState = WebSocket.OPEN
    healed.onopen!(new Event('open'))
    expect(slots[1].status.value).toBe('connected')
  })

  it("focus churn does not reset a parked waiter's failed tombstone", () => {
    // 5 streaming sockets → a 6th mount parks. Drive its slot-free poll past
    // MAX_RETRIES so the degraded tombstone surfaces, then fire a focus
    // lifecycle kick: connect() for a still-parked entry must NOT clear the
    // tombstone — the old unconditional clear flipped the banner back to
    // "Connecting…" on every tab focus.
    const store = useConversationStore()
    for (let i = 0; i < MAX_CONNECTIONS; i++) {
      const id = `conv-busy-${i}`
      store.startConversation(id)
      const { ws } = mount(id)
      ws.readyState = WebSocket.OPEN
      ws.onopen!(new Event('open'))
      store.startThinking(id) // streaming → not evictable
    }

    const parked = mount('conv-parked')
    expect(parked.status.value).toBe('connecting')

    // 4 polls at 5s: the 4th tombstones (retries >= MAX_RETRIES).
    vi.advanceTimersByTime(20_000)
    expect(_failedConversations.has('conv-parked')).toBe(true)
    expect(parked.status.value).toBe('failed')

    window.dispatchEvent(new Event('focus'))

    expect(_failedConversations.has('conv-parked')).toBe(true)
    expect(parked.status.value).toBe('failed')
  })
})

describe('useWebSocket terminal close codes and stable reset', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.clearAllMocks()
    setActivePinia(createPinia())
    // _connections is module state: earlier suites (esp. the cap block) leave
    // entries behind, which would satisfy connect()'s "already connected"
    // early-return and leave mount() without a fresh socket.
    closeAllConnections()
    localStorage.clear()
    instances = []
    vi.stubGlobal('WebSocket', FakeWebSocket)
    conversationsApi.getMessages.mockResolvedValue([])
    conversationsApi.getTasks.mockResolvedValue([])
    conversationsApi.getLatestRun.mockResolvedValue(null)
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('close code 4001 stops retrying and redirects to login', () => {
    // Session expired: the server now accepts first and closes with 4001
    // (pre-accept close was answered as HTTP 403, leaving the browser with
    // 1006 → an infinite "connecting" loop on a dead session).
    useConversationStore().startConversation('conv-4001')
    const { ws, status } = mount('conv-4001')

    ws.onclose!({ code: 4001 } as CloseEvent)

    expect(vi.mocked(redirectToLogin)).toHaveBeenCalledTimes(1)
    expect(status.value).toBe('failed')
    const before = instances.length
    vi.advanceTimersByTime(60_000)
    expect(instances.length).toBe(before) // no zombie ladder
  })

  it('close code 4403 stops auto retry; send stays dead but reconnect() works', () => {
    useConversationStore().startConversation('conv-4403')
    const { ws, status, send, reconnect } = mount('conv-4403')

    ws.onclose!({ code: 4403 } as CloseEvent)

    // No access — redirecting to login would be wrong.
    expect(vi.mocked(redirectToLogin)).not.toHaveBeenCalled()
    expect(status.value).toBe('failed')
    const before = instances.length
    vi.advanceTimersByTime(60_000)
    expect(instances.length).toBe(before)

    // send() must not silently revive the stopped ladder.
    expect(send({ type: 'ping' })).toBe(false)
    expect(instances.length).toBe(before)

    // An explicit user action starts over with a fresh (non-terminal) entry.
    expect(reconnect()).toBe(true)
    expect(instances.length).toBe(before + 1)
  })

  it('close code 4409 walks the normal backoff ladder (not terminal)', () => {
    useConversationStore().startConversation('conv-4409')
    const { ws } = mount('conv-4409')

    ws.onclose!({ code: 4409 } as CloseEvent)
    vi.advanceTimersByTime(1300) // fast phase: 1s (+20% jitter) < 1300
    expect(instances.length).toBe(2)

    // Second failure climbs to the 2s phase — 1300ms must NOT be enough,
    // proving neither a reset-to-fast (the old onopen bug) nor a stop.
    instances[1].onclose!({ code: 4409 } as CloseEvent)
    vi.advanceTimersByTime(1300)
    expect(instances.length).toBe(2)
    vi.advanceTimersByTime(1500) // cumulative 2800 > 2s + jitter
    expect(instances.length).toBe(3)
  })

  it('a close with no code still retries', () => {
    // Callers/tests that fire onclose without a CloseEvent payload must keep
    // working: only explicit 4001/4403 are terminal.
    useConversationStore().startConversation('conv-nocode')
    const { ws } = mount('conv-nocode')

    ws.onclose!({} as CloseEvent)
    vi.advanceTimersByTime(1300)

    expect(instances.length).toBe(2)
  })

  it('retries reset only after the connection stays stable for STABLE_RESET_MS', () => {
    useConversationStore().startConversation('conv-stable')
    const { ws } = mount('conv-stable')

    // Round 1: a failure climbs the ladder to retries = 1.
    ws.onclose!({} as CloseEvent)
    vi.advanceTimersByTime(1300)
    expect(instances.length).toBe(2)

    // The next attempt opens but dies almost immediately: with the old
    // immediate reset this collapsed back to the 1s phase (the multi-tab
    // kick storm pinned every ladder at 1s forever).
    const second = instances[1]
    second.onopen!(new Event('open'))
    second.onclose!({} as CloseEvent)
    vi.advanceTimersByTime(1300)
    expect(instances.length).toBe(2) // 2s phase: 1300 not enough
    vi.advanceTimersByTime(1500)
    expect(instances.length).toBe(3)

    // A connection that survives STABLE_RESET_MS earns the fast phase back.
    const third = instances[2]
    third.onopen!(new Event('open'))
    vi.advanceTimersByTime(STABLE_RESET_MS + 100)
    third.onclose!({} as CloseEvent)
    vi.advanceTimersByTime(1300)
    expect(instances.length).toBe(4)
  })

  it('user_selection_recorded closes the dialog in every tab', () => {
    // Multi-tab: when one tab answers the confirmation, the frame multicasts
    // to all sockets — the other tab's dialog must close too, or it lingers
    // until clicked and the answer then bounces with WS_PROMPT_NOT_PENDING.
    const store = useConversationStore()
    store.startConversation('conv-prompt')
    const { ws } = mount('conv-prompt')

    fire(ws, {
      type: 'user_selection_required',
      prompt_id: 'p1',
      field_key: 'confirm',
      question: 'Proceed?',
      options: [],
    })
    expect(store.pendingPrompts).toHaveLength(1)

    fire(ws, {
      type: 'user_selection_recorded',
      prompt_id: 'p1',
      message_id: 'm1',
      content: 'yes',
    })
    expect(store.pendingPrompts).toHaveLength(0)
    expect(store.messages.filter((m) => m.id === 'm1')).toHaveLength(1)

    // A duplicate frame (resent / racing tab) must not double-append.
    fire(ws, {
      type: 'user_selection_recorded',
      prompt_id: 'p1',
      message_id: 'm1',
      content: 'yes',
    })
    expect(store.messages.filter((m) => m.id === 'm1')).toHaveLength(1)
  })
})

describe('useWebSocket refusal / content-filter affordance', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    setActivePinia(createPinia())
    localStorage.clear()
    instances = []
    vi.stubGlobal('WebSocket', FakeWebSocket)
    conversationsApi.getMessages.mockResolvedValue([])
    conversationsApi.getTasks.mockResolvedValue([])
    conversationsApi.getLatestRun.mockResolvedValue(null)
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('empty-content refusal ends with an error bubble instead of vanishing', () => {
    // The refusal/content_filtered session events have no client handler;
    // without this branch a refusal that streamed no text settled streaming
    // with zero messages — the turn disappeared live until a reload.
    const store = useConversationStore()
    store.startConversation('conv-a')
    const { ws } = mount('conv-a')

    fire(ws, { type: 'stream_end', message_id: 'r1', stop_reason: 'refusal' })

    expect(store.isStreaming).toBe(false)
    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].isError).toBe(true)
    expect(store.messages[0].content).toBe(i18n.global.t('errors.MODEL_REFUSED'))
  })

  it('refusal after streamed text keeps the text and appends the notice', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    const { ws } = mount('conv-a')
    fire(ws, { type: 'stream_delta', delta: 'I cannot help with that.' })

    fire(ws, { type: 'stream_end', message_id: 'r2', stop_reason: 'refusal' })

    expect(store.isStreaming).toBe(false)
    expect(store.messages).toHaveLength(2)
    expect(store.messages[0].content).toBe('I cannot help with that.')
    expect(store.messages[0].isError).toBeFalsy()
    expect(store.messages[1].isError).toBe(true)
    expect(store.messages[1].content).toBe(i18n.global.t('errors.MODEL_REFUSED'))
  })

  it('content_filter stop reason bubbles the filter notice', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    const { ws } = mount('conv-a')

    fire(ws, { type: 'stream_end', message_id: 'f1', stop_reason: 'content_filter' })

    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].isError).toBe(true)
    expect(store.messages[0].content).toBe(i18n.global.t('errors.CONTENT_FILTERED'))
  })

  it('task stream_end with refusal stop reason does not bubble', () => {
    const store = useConversationStore()
    store.startConversation('conv-a')
    const { ws } = mount('conv-a')

    fire(ws, { type: 'stream_end', message_id: 'r3', task_id: 't1', stop_reason: 'refusal' })

    expect(store.messages).toHaveLength(0)
  })
})
