import { ref, watch, computed, reactive } from 'vue'
import type { Ref } from 'vue'
import { useConversationStore } from '@/stores/conversation'
import { useKnowledgeStore } from '@/stores/knowledge'
import { useMemoryStore } from '@/stores/memory'
import { conversationsApi } from '@/api/conversations'
import { redirectToLogin } from '@/api/client'
import { apiBase } from '@/utils/basePath'
import { i18n } from '@/i18n'
import { translateErrorCode } from '@/utils/apiError'
import type { WsStatus, WsMessage, ToolCallRecord, ImageRecord, AttachmentRecord, SelectionPrompt, PersonalMemory, EpisodicMemory, TurnPhase } from '@/types'

// Fast phase: the common blip (dropped frame, one-second reverse-proxy
// reload) is usually over by the second attempt.
// Exported for tests, which assert the ladder outlives it.
export const MAX_RETRIES = 3
const BACKOFF_MS = [1000, 2000, 4000]
// Slow phase: a backend/reverse-proxy restart takes tens of seconds, so the
// ladder must keep going. Reconnection NEVER gives up — see _scheduleRetry.
const SLOW_BACKOFF_MS = [8000, 15_000, 30_000]
// ±20% jitter so a server restart doesn't have every open tab retry in
// lockstep.
const JITTER_RATIO = 0.2
const PING_INTERVAL_MS = 30_000
// Half-open detection: the server answers every ping with a pong, so a
// healthy connection always produces a frame within one interval. 3× gives
// slack for busy agent runs where the server event loop may lag.
const STALE_MS = PING_INTERVAL_MS * 3
export const MAX_CONNECTIONS = 5
// A connection must survive this long before its backoff ladder resets to
// the fast phase. onopen used to reset retries immediately, so any churn
// where every attempt briefly handshakes (two tabs kicked/reconnecting, a
// flapping proxy) pinned the ladder at 1s forever. 10s is far longer than
// a kick cycle but well under PING_INTERVAL_MS, so a genuinely healthy
// connection resets before its first ping.
export const STABLE_RESET_MS = 10_000

interface ConnectionEntry {
  ws: WebSocket | null
  status: Ref<WsStatus>
  retries: number
  retryTimer: ReturnType<typeof setTimeout> | null
  pingTimer: ReturnType<typeof setInterval> | null
  // Armed on open, fires STABLE_RESET_MS later to reset retries — cleared
  // on every close/reopen so a short-lived socket never resets the ladder.
  stableTimer: ReturnType<typeof setTimeout> | null
  // Terminal close codes (4001 session expired / 4403 no access): stop the
  // automatic ladder entirely — retrying cannot succeed without user action.
  terminal: boolean
  connectedConversationId: string | null
  terminalMessageId: string | null
  // Stashed between the context_exceeded event and its paired stream_end —
  // the actionable bubble materializes once the turn fully settles.
  pendingContextExceeded: { configId: string | null } | null
  lastMessageAt: number
  staleProbeSent: boolean
}

// Module-level state: one entry per conversation with an open WS
const _connections = new Map<string, ConnectionEntry>()

// Structural revision of _connections. The Map itself is not reactive, and the
// status computed tracks only the statusRef it read at evaluation time —
// replacing an entry (cleanup + connect() building a fresh entry with a new
// ref) would strand the computed on the orphaned ref: the new socket opens
// 'connected' but the banner keeps reading 'disconnected'. Bumping this
// counter on every delete/set re-arms the computed. (_failedConversations
// alone can't cover it: deleting an absent key is a no-op trigger.)
const _connRevision = ref(0)

// Conversations whose connection has been down past the fast phase. Retries
// continue in the background (the ladder never terminates), but the UI needs
// to distinguish "reconnecting, be patient" from "this is not coming back on
// its own" — the status computed checks this set first. Reactive so the
// computed re-runs when a conversation enters/leaves the degraded state (a
// plain Set mutation never triggers it, leaving the UI stuck on
// 'disconnected'). Cleared by a successful open and by connect().
// Exported for tests: the close paths must purge stale entries, else the set
// grows one entry per conversation that degraded and was then closed/deleted.
export const _failedConversations = reactive(new Set<string>())

// Lifecycle listeners are bound once, on the first connection. Background-tab
// timer throttling can push the next backoff tick minutes into the future, so
// "the user came back to this tab" is the strongest available signal that it
// is worth trying now.
let _lifecycleBound = false

function _bindLifecycleListeners(kick: () => void) {
  if (_lifecycleBound || typeof window === 'undefined') return
  _lifecycleBound = true
  window.addEventListener('online', kick)
  window.addEventListener('focus', kick)
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') kick()
  })
}

/** Map a server prompt payload to the store's SelectionPrompt shape.
 *
 * Shared by the live `user_selection_required` event and the `sync` replay of
 * prompts still awaiting input, so both paths agree on the field names. */
function _promptFromEvent(data: Record<string, unknown>): SelectionPrompt {
  return {
    promptId: data.prompt_id as string,
    fieldKey: data.field_key as string ?? '',
    question: data.question as string,
    options: (data.options ?? []) as SelectionPrompt['options'],
    allowOther: data.allow_other as boolean ?? true,
    kind: (data.kind as SelectionPrompt['kind']) ?? 'selection',
    title: data.title as string | undefined,
    message: data.message as string | undefined,
    secret: data.secret as boolean | undefined,
    taskId: data.task_id as string | undefined,
    serviceKey: data.service_key as string | undefined,
    environment: data.environment as string | undefined,
    saveToProjectSecrets: data.save_to_project_secrets as boolean | undefined,
    saveToUserTokens: data.save_to_user_tokens as boolean | undefined,
  }
}

/** Close the oldest idle (non-streaming) connection to stay under the limit.
 * The victim is downgraded to a parked waiter (keeps its map entry and polls
 * for a slot) instead of being deleted: nothing re-arms an id that left the
 * map (the lifecycle kick iterates only known ids and the conversationId
 * watch only fires on switch), so a hard-deleted entry stranded that
 * conversation on "Connecting…" forever. The currently displayed
 * conversation is never a victim. Returns true if a socket was freed. */
function _closeOldestIdle(
  excludeId: string,
  open: (id: string, entry: ConnectionEntry) => void,
): boolean {
  const conv = useConversationStore()
  for (const [id, entry] of _connections) {
    if (id === excludeId) continue
    if (id === conv.conversationId) continue
    if (conv.streamingIds[id]) continue
    // Only an ESTABLISHED socket frees real capacity when closed; a parked
    // waiter or a mid-handshake entry holds no socket to give back.
    if (!entry.ws || entry.ws.readyState !== WebSocket.OPEN) continue
    _parkWaiter(id, entry, open)
    return true
  }
  return false
}

/** Entries currently holding a socket. The cap is on live sockets — parked
 *  waiters (ws === null) sit in a queue outside it and must not inflate the
 *  count, or a backlog of parked ids would block every future connection. */
function _socketCount(): number {
  let n = 0
  for (const entry of _connections.values()) {
    if (entry.ws !== null) n++
  }
  return n
}

/** Downgrade an entry to a parked waiter: no socket, status 'connecting', and
 *  a 5 s poll that opens a socket as soon as a slot frees. Shared by the cap
 *  park path and by _closeOldestIdle's soft eviction. ``open`` is the
 *  composable-scoped socket opener (it closes over the dispatch pipeline). */
function _parkWaiter(
  id: string,
  entry: ConnectionEntry,
  open: (id: string, entry: ConnectionEntry) => void,
) {
  _closeSocket(entry)
  entry.status.value = 'connecting'
  entry.retries = 0
  // Re-arms the same entry instead of re-entering connect(): connect()
  // rebuilds the entry with retries: 0, so a give-up check living there was
  // dead code and a saturated server retried forever with the UI stuck on
  // 'connecting' (no degraded state ever surfaced).
  const retryWhenFull = () => {
    entry.retryTimer = setTimeout(() => {
      entry.retryTimer = null
      // No slot freed up for a while: surface the degraded state in the
      // UI, but keep waiting. A live turn always ends eventually, and
      // dropping the entry here would strand the conversation for good.
      if (entry.retries >= MAX_RETRIES) _failedConversations.add(id)
      entry.retries++
      // A stream may have ended since the last attempt, freeing a slot —
      // evict an idle connection if possible, otherwise keep waiting.
      if (_socketCount() >= MAX_CONNECTIONS && !_closeOldestIdle(id, open)) {
        retryWhenFull()
        return
      }
      open(id, entry)
    }, 5000)
  }
  retryWhenFull()
}

function _closeSocket(entry: ConnectionEntry) {
  if (entry.pingTimer) {
    clearInterval(entry.pingTimer)
    entry.pingTimer = null
  }
  if (entry.retryTimer) {
    clearTimeout(entry.retryTimer)
    entry.retryTimer = null
  }
  if (entry.stableTimer) {
    clearTimeout(entry.stableTimer)
    entry.stableTimer = null
  }
  if (entry.ws) {
    entry.ws.onopen = null
    entry.ws.onclose = null
    entry.ws.onerror = null
    entry.ws.onmessage = null
    entry.ws.close()
    entry.ws = null
  }
}

function _cleanupConnection(id: string) {
  const entry = _connections.get(id)
  if (!entry) return
  _closeSocket(entry)
  _connections.delete(id)
  _connRevision.value++
}

/** Close all WS connections (used on project/agent switch). */
export function closeAllConnections() {
  for (const id of Array.from(_connections.keys())) {
    _cleanupConnection(id)
  }
  // A switch away leaves the previous project's failed tombstones behind;
  // reconnect (connect()) re-adds them if the new attempt fails again.
  _failedConversations.clear()
}

/** Close the WS connection for a single conversation (e.g. on delete). */
export function closeConnection(id: string) {
  _cleanupConnection(id)
  // A deleted conversation's failed marker would otherwise live forever —
  // the only removal path was a later connect() for the same id, and a
  // deleted id is never reopened. Keep the tombstone set bounded.
  _failedConversations.delete(id)
}

export function useWebSocket(conversationId: Ref<string | null>) {
  const conv = useConversationStore()
  const knowledge = useKnowledgeStore()
  const memory = useMemoryStore()

  const status = computed<WsStatus>(() => {
    _connRevision.value // dependency: re-read the Map after an entry swap
    if (!conversationId.value) return 'disconnected'
    if (_failedConversations.has(conversationId.value)) return 'failed'
    return _connections.get(conversationId.value)?.status.value ?? 'disconnected'
  })

  function connect(id: string) {
    // Network back / tab visible / window focused: retry every known
    // connection at once instead of waiting out a throttled backoff timer.
    _bindLifecycleListeners(() => {
      const ids = Array.from(new Set([..._connections.keys(), ..._failedConversations]))
      for (const cid of ids) connect(cid)
    })
    // If already connected and open, just ensure status is correct
    const existing = _connections.get(id)
    if (existing?.ws && existing.ws.readyState === WebSocket.OPEN) {
      existing.status.value = 'connected'
      return
    }

    // Enforce max connections. Replacing an entry that holds a socket reuses
    // its slot, so only a socketless id may evict another connection — the
    // lifecycle kick reconnects a retrying background id and would otherwise
    // close a healthy (possibly visible) connection for no capacity gain. A
    // capacity-full waiter is parked with ws === null and holds NO slot:
    // treating it like an active entry let the lifecycle kick open a socket
    // for every parked conversation on top of the limit.
    const parked = existing !== undefined && existing.ws === null
    if ((!existing || parked) && _socketCount() >= MAX_CONNECTIONS && !_closeOldestIdle(id, _open)) {
      // Already parked: its retry chain keeps polling for a freed slot.
      // Replacing the entry would orphan that timer, which could later fire
      // and open a socket outside the cap.
      if (parked) return
      // Every existing connection is streaming a live run. Evicting one
      // would permanently kill that conversation's UI updates: its entry is
      // deleted, streamingIds[id] never clears (events stop arriving) and
      // the conversationId watch never refires, so the sidebar shows
      // "运行中" forever. Refuse this connection instead and retry shortly,
      // in case a stream ends and a slot frees up.
      const statusRef = ref<WsStatus>('connecting')
      const entry: ConnectionEntry = {
        ws: null,
        status: statusRef,
        retries: 0,
        retryTimer: null,
        pingTimer: null,
        stableTimer: null,
        terminal: false,
        connectedConversationId: null,
        terminalMessageId: null,
        pendingContextExceeded: null,
        lastMessageAt: 0,
        staleProbeSent: false,
      }
      _connections.set(id, entry)
      _connRevision.value++
      _parkWaiter(id, entry, _open)
      return
    }

    // Clean up any broken connection for this ID
    if (existing) {
      _cleanupConnection(id)
    }

    // A fresh attempt clears the failed marker; retries start over. Only on
    // the real-attempt path — the parked early-return above must keep the
    // degraded state honest (focus/visibility churn would otherwise flip a
    // parked waiter back to 'connecting' on every tab focus).
    _failedConversations.delete(id)

    const statusRef = ref<WsStatus>('connecting')
    const entry: ConnectionEntry = {
      ws: null,
      status: statusRef,
      retries: 0,
      retryTimer: null,
      pingTimer: null,
      stableTimer: null,
      terminal: false,
      connectedConversationId: null,
      terminalMessageId: null,
      pendingContextExceeded: null,
      lastMessageAt: 0,
      staleProbeSent: false,
    }
    _connections.set(id, entry)
    _connRevision.value++
    _open(id, entry)
  }

  function _open(id: string, entry: ConnectionEntry) {
    let errorFired = false
    const proto = location.protocol === 'https:' ? 'wss' : 'ws'
    const ws = new WebSocket(`${proto}://${location.host}${apiBase}/ws/conversations/${id}`)
    entry.ws = ws
    // A previous attempt's stability timer must never reset retries for this
    // new socket: _scheduleRetry → _open does not go through _closeSocket,
    // so without this the stale timer would fire mid-handshake and collapse
    // the ladder.
    if (entry.stableTimer) {
      clearTimeout(entry.stableTimer)
      entry.stableTimer = null
    }

    ws.onopen = () => {
      entry.connectedConversationId = id
      entry.status.value = 'connected'
      entry.lastMessageAt = Date.now()
      entry.staleProbeSent = false
      _failedConversations.delete(id)
      // Drop any backoff still pending: with the ladder now unbounded there is
      // always a timer armed, and letting it fire would open a second socket
      // on top of this healthy one (every delta would then arrive twice).
      if (entry.retryTimer) {
        clearTimeout(entry.retryTimer)
        entry.retryTimer = null
      }
      // Reset the ladder only after the connection PROVES stable — an
      // immediate reset meant every briefly-successful attempt (kicked by a
      // second tab, flapping proxy) restarted the fast 1s phase forever.
      entry.stableTimer = setTimeout(() => {
        entry.stableTimer = null
        // identity guard: the entry may already belong to a later socket.
        if (entry.ws === ws) entry.retries = 0
      }, STABLE_RESET_MS)
      _startPing(id, entry)
      // Reconcile local streaming state on EVERY successful connection, not
      // just reconnects: a connection that died while the server turn kept
      // running (and finished before the retries gave up) leaves
      // isStreaming/isThinking/stale streamingContent behind with no event
      // to clear them — the server sends nothing once the turn is over —
      // and the panel would show "正在输出…" / "运行中" forever.
      // preserveDraft keeps the localStorage draft so loadHistory →
      // _applyDraft can rebuild an interrupted-execution recovery message.
      conv.clearStreamingState(id, { preserveDraft: true })
      // Prompts are live-session state, replayed by the server's sync frame
      // below only while a turn is still waiting on the user. Clear the
      // local dialogs first: after a server restart / session expiry no
      // sync arrives, and a stale user_confirm would otherwise sit there
      // answering a Future that no longer exists.
      conv.clearPendingPrompts(id)
      void _reloadHistory(id)
    }

    ws.onmessage = (event) => {
      // Any frame (including the server's {type:'pong'} reply) proves the
      // connection is alive — refresh the watchdog timestamp before parsing.
      entry.lastMessageAt = Date.now()
      entry.staleProbeSent = false
      try {
        const msg = JSON.parse(event.data as string) as WsMessage
        _dispatch(id, msg, entry)
      } catch {
        // ignore malformed frames
      }
    }

    ws.onclose = (event) => {
      if (errorFired) return
      // The socket this stability timer was judging just died — without this
      // clear it would still fire mid-backoff (entry.ws is NOT nulled by
      // onclose) and wrongly collapse the ladder to its fast phase.
      if (entry.stableTimer) {
        clearTimeout(entry.stableTimer)
        entry.stableTimer = null
      }
      if (entry.status.value === 'connected') {
        entry.status.value = 'disconnected'
      }
      // Terminal codes need user action — retrying can only hammer a server
      // that will keep refusing (4001 = session expired; 4403 = no access).
      // Everything else (1006, 4409 superseded, missing code from older
      // callers/tests) stays on the normal ladder.
      const code = (event as CloseEvent | undefined)?.code
      if (code === 4001 || code === 4403) {
        entry.terminal = true
        entry.status.value = 'failed'
        if (entry.retryTimer) {
          clearTimeout(entry.retryTimer)
          entry.retryTimer = null
        }
        if (code === 4001) redirectToLogin()
        return
      }
      _scheduleRetry(id, entry)
    }

    ws.onerror = () => {
      errorFired = true
      entry.status.value = 'disconnected'
      _scheduleRetry(id, entry)
    }
  }

  async function _reloadHistory(id: string) {
    try {
      const [messages, tasks, latestRun, continuation] = await Promise.all([
        conversationsApi.getMessages(id),
        conversationsApi.getTasks(id),
        conversationsApi.getLatestRun(id),
        conversationsApi.getContinuation(id),
      ])
      conv.loadHistory(messages, id)
      conv.setTasks(tasks, id)
      conv.setLastRun(latestRun, id)
      conv.setContinuation(continuation, id)
    } catch {
      // A later reconnect or manual refresh can recover the persisted history.
    }
  }

  /** Backoff for the Nth consecutive failure: 1s/2s/4s, then 8s/15s/30s. */
  function _retryDelay(retries: number): number {
    const base = retries < BACKOFF_MS.length
      ? BACKOFF_MS[retries]
      : SLOW_BACKOFF_MS[Math.min(retries - BACKOFF_MS.length, SLOW_BACKOFF_MS.length - 1)]
    const spread = base * JITTER_RATIO
    return Math.round(base - spread + Math.random() * spread * 2)
  }

  function _scheduleRetry(id: string, entry: ConnectionEntry) {
    // A terminal close (4001/4403) must not be revived by a late onerror or
    // any other path reaching here.
    if (entry.terminal) return
    // Reconnection never gives up. An outage of the reverse proxy, a sleeping
    // laptop or a captive portal routinely lasts longer than the fast ladder,
    // and this used to delete the entry outright — with connect() reachable
    // only from the conversationId watch, the conversation then stayed dead
    // until the user switched away and back, and every send failed with
    // "WebSocket 未连接".
    if (entry.retries >= MAX_RETRIES) {
      // Past the fast phase: flag the degraded state for the UI. The ladder
      // below keeps running either way.
      _failedConversations.add(id)
    }
    // Never stack two ladders on one entry (onerror and onclose can both land
    // before the first timer fires).
    if (entry.retryTimer) return
    entry.retryTimer = setTimeout(() => {
      entry.retryTimer = null
      entry.retries++
      _open(id, entry)
    }, _retryDelay(entry.retries))
  }

  function _dispatch(convId: string, msg: WsMessage, entry: ConnectionEntry) {
    // Background connections stay open after switching conversations, so
    // global (non-conversation-scoped) stores must only be updated when this
    // event belongs to the conversation currently shown in the UI.
    const isActiveConversation = convId === conv.conversationId
    switch (msg.type) {
      case 'sync': {
        // Prompts still waiting on user input, replayed by the server when a
        // client connects to a conversation sitting on a user_confirm (the
        // dialog lives only in client memory + the live session — the message
        // history has no trace of it, so a conversation switch used to come
        // back with the agent still waiting and no dialog).
        const prompts = ((msg.prompts as Array<Record<string, unknown>> | null | undefined) ?? [])
          .map(_promptFromEvent)
        conv.applySync(convId, {
          streamingContent: (msg.streaming_text as string) || '',
          thinking: (msg.thinking as string) || '',
          phase: (msg.phase as TurnPhase | undefined) ?? null,
          prompts,
          // The server sends snake_case tool-call fields (call_id, task_id,
          // current_step, next_step). Passed through unmapped, callId would
          // be undefined on every card: completeToolCall and the
          // user_selection_required match would never resolve them, and the
          // end-of-turn snapshot would flag live successful tools as errors.
          toolCalls: ((msg.tool_calls as Array<Record<string, unknown>> | null | undefined) ?? []).map((tc) => ({
            callId: tc.call_id as string,
            tool: (tc.tool as string) ?? '',
            input: (tc.input ?? {}) as Record<string, unknown>,
            output: tc.output as Record<string, unknown> | undefined,
            status: (tc.status as ToolCallRecord['status']) ?? 'running',
            taskId: tc.task_id as string | undefined,
            currentStep: tc.current_step as string | undefined,
            nextStep: tc.next_step as string | undefined,
          })),
        })
        // A prompt awaiting input keeps its user_confirm call "running" in the
        // server's snapshot (the tool returns only after the answer). The live
        // event settles the card when the dialog appears; the replay must do
        // the same or the restored dialog sits beside a spinning card.
        let unsettled = prompts.length
        for (const tc of conv.getActiveToolCalls(convId)) {
          if (unsettled === 0) break
          if (tc.tool === 'user_confirm' && tc.status === 'running') {
            conv.completeToolCall(tc.callId, {}, 'done', convId)
            unsettled--
          }
        }
        break
      }
      case 'stream_delta':
        conv.appendDelta(msg.delta as string, msg.task_id as string | undefined, convId)
        break
      case 'thinking_delta':
        // Reasoning trace of the live turn — buffered for the streaming
        // ThinkingBlock and snapshotted onto the message at stream_end.
        conv.appendThinkingDelta(msg.delta as string, convId)
        break
      case 'thinking_end':
        // The model stopped reasoning for this iteration — collapse the
        // live thinking block (content that follows renders normally).
        conv.endThinking(convId)
        break
      case 'turn_status':
        // Phase frames (and 5s heartbeats) keep the status line alive during
        // TTFT / long tools / compression, when no delta is flowing.
        conv.setTurnStatus(
          msg.phase as TurnPhase,
          {
            tool: msg.tool as string | undefined,
            callId: msg.call_id as string | undefined,
            heartbeat: msg.heartbeat as boolean | undefined,
          },
          convId,
        )
        break
      case 'stream_end': {
        const messageId = msg.message_id as string | undefined
        const taskId = msg.task_id as string | undefined
        const interrupted = (msg.stop_reason as string) === 'interrupted'
        if (messageId && messageId === entry.terminalMessageId) {
          entry.terminalMessageId = null
          break
        }
        if (taskId) {
          // Task stream end: route to per-task finalize
          conv.finalizeStreaming(messageId ?? `task-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`, taskId, convId)
        } else if (conv.hasStreamingContent(convId)) {
          // interrupted: snapshot the partial output as an "interrupted"
          // message (the agent keeps going with the injected instruction).
          conv.finalizeStreaming(messageId ?? `assistant-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`, undefined, convId, { interrupted })
        } else if (interrupted) {
          // Empty interrupted snapshot (injection consumed at the first step
          // boundary — nothing had streamed yet). The agent is still running;
          // do not stop the streaming flag, no partial content to snapshot.
          break
        } else {
          conv.stopStreaming(convId)
          // Defensive: a main-stream end with no taskId means the turn is
          // over — any prompt still awaiting user input can never be
          // answered (the server-side Future already timed out or the turn
          // errored). Clear them so the next user_confirm starts clean
          // instead of stacking dialogs on a zombie.
          conv.clearPendingPrompts(convId)
        }
        // Context overflow: materialize the actionable hint AFTER the settle
        // chain so any partial-content snapshot precedes it. The stop_reason
        // fallback covers a lost context_exceeded frame (button then falls
        // back to the store's selected model).
        const ctxEx = entry.pendingContextExceeded
        entry.pendingContextExceeded = null
        if (!taskId && (ctxEx || (msg.stop_reason as string) === 'context_exceeded')) {
          conv.addMessage({
            id: `ctxex-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
            role: 'assistant',
            content: i18n.global.t('errors.CONTEXT_EXCEEDED'),
            isError: true,
            action: 'open_context_settings',
            actionConfigId: ctxEx?.configId ?? undefined,
            timestamp: Date.now(),
          }, convId)
        }
        // Refusal / content filter: the paired session events (refusal,
        // content_filtered) reach the client but have no handler, and with
        // empty content the else-branch above settles streaming without any
        // message — the turn vanishes live until a reload surfaces the
        // failed run row. Same always-attach pattern as the context-overflow
        // hint: an error bubble lands after whatever partial text streamed.
        const stop = msg.stop_reason as string
        if (!taskId && (stop === 'refusal' || stop === 'content_filter')) {
          conv.addMessage({
            id: `stop-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
            role: 'assistant',
            content: i18n.global.t(
              stop === 'refusal' ? 'errors.MODEL_REFUSED' : 'errors.CONTENT_FILTERED',
            ),
            isError: true,
            timestamp: Date.now(),
          }, convId)
        }
        break
      }
      case 'input_queued':
        // Injection accepted into the queue — backfill the optimistic
        // message's server id (null in the claim-window buffer path).
        conv.markInputQueued((msg.message_id as string | null) ?? null, (msg.content as string) ?? '', convId)
        break
      case 'user_message_injected':
        // The message was persisted AND consumed by the agent — replace the
        // optimistic id and move it after the interrupted snapshot.
        conv.confirmInjected((msg.message_id as string) ?? '', (msg.content as string) ?? '', convId)
        break
      case 'user_selection_recorded':
        // A confirmation-dialog answer persisted as a real user row — there
        // is no optimistic entry to settle (the dialog dismissal is local),
        // so append the row directly, deduped by its deterministic id.
        // Multi-tab: the OTHER tab's dialog must close too, or it lingers
        // until clicked (answer then bounces with WS_PROMPT_NOT_PENDING).
        // Idempotent no-op on the tab that just answered.
        conv.removePendingPrompt((msg.prompt_id as string) ?? '', convId)
        conv.recordSelectionAnswer((msg.message_id as string) ?? '', (msg.content as string) ?? '', convId)
        break
      case 'input_rejected':
      case 'input_not_processed':
        // Settled without the agent consuming it (validation failure, or the
        // turn ended first) — attach the server's notice to the message.
        // Unlike 'error', the streaming state is NOT cleared: the turn may
        // still be running.
        conv.rejectInjected((msg.content as string) ?? '', (msg.message as string) ?? 'Message was not processed.', convId, (msg.message_id as string | null) ?? null)
        break
      case 'token_update':
        conv.setTokens(msg.used as number, msg.budget as number, convId)
        // Newer servers piggyback context occupancy on the same event; a
        // legacy payload without the fields leaves the meter untouched.
        if (msg.context_tokens != null) {
          conv.setContextOccupancy(
            msg.context_tokens as number,
            (msg.context_window as number | null) ?? null,
            convId,
          )
        }
        break
      case 'turn_token_usage':
        // Sent after the turn-end commit — the badge for the message
        // stream_end already finalized. null message_id = the turn left no
        // row; nothing to badge, and the DB value arrives with the next load.
        if (msg.message_id != null && msg.token_count != null) {
          conv.setMessageTokenCount(
            msg.message_id as string,
            msg.token_count as number,
            convId,
          )
        }
        break
      case 'knowledge_loaded':
        conv.setLoadedKnowledge((msg.files ?? msg.slugs) as string[], convId)
        if (isActiveConversation) knowledge.setLoadedThisTurn((msg.files ?? msg.slugs) as string[])
        break
      case 'knowledge_updated':
        if (isActiveConversation) knowledge.triggerRefresh()
        break
      case 'conversation_updated':
        // A scheduled task delivered its result into this conversation (or
        // another out-of-band writer persisted a message) — no stream events
        // accompany it, so pull the persisted history in.
        void _reloadHistory(convId)
        break
      case 'task_plan_created':
        conv.setTasks(msg.tasks, convId)
        break
      case 'task_started':
        conv.updateTask(msg.task_id as string, {
          status: 'running',
          currentStep: msg.current_step as string | undefined,
          nextStep: msg.next_step as string | undefined,
          progressCompleted: msg.progress_completed as number | undefined,
          progressTotal: msg.progress_total as number | undefined,
          // Model that actually executes this subtask (auto routing).
          modelName: msg.actual_model as string | undefined,
        }, convId)
        break
      case 'task_progress':
        conv.updateTask(msg.task_id as string, {
          currentStep: msg.current_step as string | undefined,
          nextStep: msg.next_step as string | undefined,
          progressCompleted: msg.progress_completed as number | undefined,
          progressTotal: msg.progress_total as number | undefined,
        }, convId)
        break
      case 'task_completed':
        conv.updateTask(msg.task_id as string, { status: 'completed', summary: msg.summary as string | undefined }, convId)
        break
      case 'task_failed':
        conv.updateTask(msg.task_id as string, { status: 'failed', error: msg.error as string | undefined }, convId)
        break
      case 'task_skipped':
        conv.updateTask(msg.task_id as string, { status: 'skipped', error: msg.error as string | undefined }, convId)
        break
      case 'loop_status':
      case 'goal_status':
        // Full row from the engine / command ack, or the mark_goal_complete
        // tool's partial {status} — the store merges partials.
        conv.setContinuation(msg, convId)
        break
      case 'tool_call_preparing':
        conv.addToolCall({
          callId: msg.call_id as string,
          tool: msg.tool as string,
          input: {},
          status: 'preparing',
          taskId: msg.task_id as string | undefined,
        } satisfies ToolCallRecord, convId)
        break
      case 'tool_call_start':
        conv.upgradeToolCall(
          msg.call_id as string,
          (msg.input ?? {}) as Record<string, unknown>,
          {
            taskId: msg.task_id as string | undefined,
            currentStep: msg.current_step as string | undefined,
            nextStep: msg.next_step as string | undefined,
          },
          convId,
        )
        break
      case 'tool_call_end': {
        const output = (msg.output ?? {}) as Record<string, unknown>
        const tcStatus = (msg.status as ToolCallRecord['status'])
          ?? (output.error ? 'error' : 'done')
        conv.completeToolCall(msg.call_id as string, output, tcStatus, convId)
        break
      }
      case 'context_usage':
        conv.setContextUsage({
          staticFiles: (msg.static_files ?? 0) as number,
          dynamicFiles: (msg.dynamic_files ?? 0) as number,
          deferredFiles: (msg.deferred_files ?? 0) as number,
          overflowFiles: (msg.overflow_files ?? 0) as number,
          conversationHistoryTokens: (msg.conversation_history_tokens ?? 0) as number,
          pendingTaskTokens: (msg.pending_task_tokens ?? 0) as number,
          totalBudget: (msg.total_budget ?? 0) as number,
        }, convId)
        break
      case 'knowledge_dynamic_load':
        if (isActiveConversation) knowledge.addDynamicLoad({ slug: msg.slug as string, boundToTask: (msg.task_id as string) ?? null })
        break
      case 'knowledge_dynamic_unload': {
        const unloadSlugs = (msg.slugs as string[] | undefined) ?? (msg.slug ? [msg.slug as string] : [])
        if (isActiveConversation) for (const s of unloadSlugs) knowledge.removeDynamicLoad(s)
        break
      }
      case 'model_selected':
        // tier is the auto-routing tier ("low"/"mid"/"high"), only set on auto
        // turns; explicit selections show the model id alone. The provider is
        // not stored — the model id already identifies it.
        conv.setModelInfo((msg.tier ?? '') as string, (msg.model ?? '') as string, convId)
        break
      case 'image_output': {
        // Guard against a malformed/partial payload — addStreamingImages
        // would otherwise push undefined into the store's list.
        const images = Array.isArray(msg.images) ? (msg.images as ImageRecord[]) : []
        if (images.length > 0) conv.addStreamingImages(images, convId)
        // removed the IndexedDB cache write here — cacheImages
        // downloaded every image to an object store that nothing ever read
        // (display goes straight through /api/media), so it was pure network
        // + storage waste. Delete utils/imageCache.ts too.
        break
      }
      case 'file_output': {
        const files = Array.isArray(msg.files) ? (msg.files as AttachmentRecord[]) : []
        if (files.length > 0) conv.addStreamingFiles(files, convId)
        break
      }
      case 'user_selection_required':
        conv.addPendingPrompt(_promptFromEvent(msg), convId)
        // Mark the running user_confirm tool call as done so UI stops showing "工具运行中"
        for (const tc of conv.getActiveToolCalls(convId)) {
          if (tc.tool === 'user_confirm' && tc.status === 'running') {
            conv.completeToolCall(tc.callId, {}, 'done', convId)
            break
          }
        }
        break
      case 'user_selection_cancelled':
        // The server-side prompt Future timed out or the session was aborted
        // while waiting — the dialog can never be answered. Drop exactly this
        // prompt so a zombie dialog doesn't linger after a timeout and
        // confuse the next user_confirm ("弹过一次超时后，再对话弹窗不出现/错乱").
        conv.removePendingPrompt(msg.prompt_id as string, convId)
        break
      case 'memory_saved':
        if (isActiveConversation) {
          if (msg.memory) {
            memory.addPersonalMemory(msg.memory as PersonalMemory)
          } else {
            memory.triggerRefresh()
          }
        }
        break
      case 'memory_archived':
        if (isActiveConversation) memory.archivePersonalMemory(msg.memory_id as string)
        break
      case 'episode_generated':
        // Guard the payload: EpisodicTimeline renders ep.summary and would
        // crash on an undefined entry .
        if (isActiveConversation && msg.episode) memory.addEpisode(msg.episode as EpisodicMemory)
        break
      case 'secrets_updated':
        Promise.all([
          import('@/stores/projectSecrets'),
          import('@/stores/project'),
        ]).then(([{ useProjectSecretsStore }, { useProjectStore }]) => {
          const pid = useProjectStore().currentProject?.project_id
          if (pid) useProjectSecretsStore().load(pid)
        })
        break
      case 'user_tokens_updated':
        import('@/stores/userTokens').then(({ useUserTokensStore }) => {
          useUserTokensStore().load()
        })
        break
      case 'budget_exceeded':
        conv.setTokens(msg.used as number, msg.budget as number, convId)
        break
      case 'abort_ack':
        // The agent session died (TTL expiry / user stop): the server
        // cancelled the task loop, so no further task stream events will
        // arrive — leaving streamingByTask/activeToolCalls alive here would
        // strand the conversation in a permanent "running" state. Tear down
        // every in-flight streaming state; prompts awaiting user input can
        // never be answered either, so drop those dialogs too.
        conv.clearStreamingState(convId)
        conv.clearPendingPrompts(convId)
        break
      case 'info': {
        // Non-error server notices (secret saved...). Shown as a normal
        // assistant bubble — no streaming state is touched.
        const infoText = translateErrorCode(msg.code, msg.message)
        if (infoText) {
          conv.addMessage({
            id: `info-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
            role: 'assistant',
            content: infoText,
            isError: false,
            timestamp: Date.now(),
          }, convId)
        }
        break
      }
      case 'warning': {
        // Non-fatal server-side notices (loop budget exhausted, response
        // truncation, compression timeout...). Surface as a visible
        // error-styled bubble WITHOUT touching streaming state — most
        // warnings arrive while the run is still going; the loop-exhausted
        // one is followed by its own stream_end right after.
        conv.addMessage({
          id: `warn-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
          role: 'assistant',
          content: translateErrorCode(msg.code, msg.message) || 'Warning',
          isError: true,
          timestamp: Date.now(),
        }, convId)
        break
      }
      case 'context_exceeded':
        // Arrives immediately before stream_end(stop_reason="context_exceeded").
        // Do NOT settle here and do NOT set terminalMessageId — that would
        // swallow the paired stream_end and strand isStreaming=true (Stop
        // button spins). Stash so the bubble lands AFTER any partial-content
        // snapshot the stream_end pushes (order: partial reply, then hint).
        entry.pendingContextExceeded = {
          configId: typeof msg.config_id === 'string' ? msg.config_id : null,
        }
        break
      case 'error': {
        const messageId = (msg.stream_message_id as string) ?? `err-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`
        // Only errors that ENDED the turn settle the runtime:
        // - `terminal` marks agent_turn's early turn-death errors (claim
        //   released, no stream_end will ever come — without settling, the
        //   Stop button spins forever and pending injections stay stuck);
        // - `stream_message_id` marks mid-turn failures paired with their
        //   own stream_end (terminalMessageId dedupes it below).
        // Handlers-side errors (stale prompt_id, no active session, access
        // recheck) leave the turn running — wiping streaming state there
        // killed the live turn's content while the agent kept producing.
        const terminal = msg.terminal === true || msg.stream_message_id != null
        if (terminal) {
          entry.terminalMessageId = messageId
          // Injections still pending were never consumed — surface the
          // failure on each optimistic message instead of leaving the entry
          // stuck in pendingInjected forever.
          conv.rejectAllPendingInjected(i18n.global.t('conversationStore.injectNotProcessed'), convId)
          conv.clearStreamingState(convId)
          // Any prompt awaiting user input can never be answered (the
          // session is gone) — clear them so a zombie dialog doesn't linger.
          conv.clearPendingPrompts(convId)
        }
        conv.addMessage({
          id: messageId,
          role: 'assistant',
          content: translateErrorCode(msg.code, msg.message) || 'An error occurred.',
          isError: true,
          timestamp: Date.now(),
        }, convId)
        break
      }
    }
  }

  function send(payload: WsMessage): boolean {
    const id = conversationId.value
    if (!id) return false
    const entry = _connections.get(id)
    // Terminal state: don't implicitly re-knit a ladder the close handler
    // deliberately stopped (only an explicit reconnect()/connect() does).
    if (entry?.terminal) return false
    if (!entry?.ws || entry.ws.readyState !== WebSocket.OPEN) {
      // Not connected: make sure an attempt is actually in flight. A live
      // handshake or an armed backoff must not be restarted — that would
      // reset the ladder on every Enter press during an outage.
      const inFlight =
        entry?.ws?.readyState === WebSocket.CONNECTING || !!entry?.retryTimer
      if (!inFlight) connect(id)
      return false
    }
    entry.ws.send(JSON.stringify(payload))
    return true
  }

  /** Manual retry, for the "connection lost" banner. Returns true when a new
   *  attempt was started (false when already connected). */
  function reconnect(): boolean {
    const id = conversationId.value
    if (!id) return false
    const entry = _connections.get(id)
    if (entry?.ws && entry.ws.readyState === WebSocket.OPEN) return false
    connect(id)
    return true
  }

  function abort(): boolean {
    // the caller needs to know whether the abort frame actually
    // left the client — on a dead connection the server keeps running.
    return send({ type: 'abort' })
  }

  function _startPing(_id: string, entry: ConnectionEntry) {
    if (entry.pingTimer) clearInterval(entry.pingTimer)
    entry.pingTimer = setInterval(() => {
      if (entry.ws && entry.ws.readyState === WebSocket.OPEN) {
        // Half-open detection: TCP can drop without FIN/RST (laptop sleep,
        // captive portal) — onclose never fires, sends vanish silently and
        // the UI shows "connected" forever. BUT background-tab timer
        // throttling can also starve ping/pong for minutes on a HEALTHY
        // connection; closing immediately on stale would kill it and churn
        // clearStreamingState + history reload. So the first stale tick only
        // sends a probe ping; only if the NEXT tick still has no frame
        // (probe unanswered) is the connection declared dead and closed.
        if (Date.now() - entry.lastMessageAt > STALE_MS) {
          if (entry.staleProbeSent) {
            entry.ws.close()
            return
          }
          entry.staleProbeSent = true
          entry.ws.send(JSON.stringify({ type: 'ping' }))
          return
        }
        entry.ws.send(JSON.stringify({ type: 'ping' }))
      }
    }, PING_INTERVAL_MS)
  }

  watch(
    conversationId,
    (id) => {
      if (id) {
        connect(id)
      }
      // Don't disconnect old connections - they continue in background
    },
    { immediate: true },
  )

  return { send, abort, status, reconnect }
}
