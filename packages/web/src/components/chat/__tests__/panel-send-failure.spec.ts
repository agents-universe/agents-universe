/**
 * A failed send must clear the thinking flag IT raised, but never one the
 * running turn already owned.
 *
 * The old guard was `if (!isInjection) stopThinking()` — isInjection is
 * `isStreaming || isThinking`, so an injection sent while a turn was
 * streaming WITHOUT a thinking phase raised `isThinking` via the
 * unconditional startThinking() and then skipped the cleanup: the flag stuck
 * until stream end and the status line mislabelled the rest of the turn as
 * "thinking".
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import ChatPanel from '@/components/chat/ChatPanel.vue'
import Composer from '@/components/chat/composer/Composer.vue'
import { useConversationStore } from '@/stores/conversation'
import { useProjectStore } from '@/stores/project'
import type { Project } from '@/types'

// The socket is not under test — send() fails on purpose (WS down).
vi.mock('@/composables/useWebSocket', async () => {
  const { ref } = await import('vue')
  return {
    useWebSocket: () => ({
      send: vi.fn(() => false),
      abort: vi.fn(() => true),
      status: ref('disconnected'),
      reconnect: vi.fn(),
    }),
    closeAllConnections: vi.fn(),
  }
})

const agentState = vi.hoisted(() => ({
  modelConfigs: [] as Array<{ config_id: string; model_id: string; is_system: boolean }>,
  selectedConfigId: null as string | null,
  fetchModelConfigs: vi.fn(),
  setSelectedConfigId: vi.fn(),
  agents: [],
  currentAgent: { slug: 'agent-1' },
}))

vi.mock('@/stores/agent', () => ({
  AUTO_MODEL_CONFIG_ID: 'auto',
  useAgentStore: () => agentState,
}))

vi.mock('@/api/media', () => ({
  mediaApi: { upload: vi.fn() },
}))

async function mountPanel() {
  setActivePinia(createPinia())
  useProjectStore().currentProject = { project_id: 'p-1' } as Project
  const wrapper = mount(ChatPanel, {
    props: { conversationId: 'c-1', agentSlug: 'agent-1' },
  })
  await flushPromises()
  const conv = useConversationStore()
  conv.setConversationId('c-1')
  return { wrapper, conv }
}

async function submitFailingSend(wrapper: ReturnType<typeof mount>) {
  wrapper.findComponent(Composer).vm.$emit('submit', { content: 'follow-up' })
  await flushPromises()
}

describe('ChatPanel failed send thinking flag', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('clears the flag it raised when injecting into a streaming (non-thinking) turn', async () => {
    const { wrapper, conv } = await mountPanel()
    // Mid-turn, output streaming, no reasoning phase.
    conv.appendDelta('partial reply', 'c-1')
    expect(conv.isStreaming).toBe(true)
    expect(conv.isThinking).toBe(false)

    await submitFailingSend(wrapper)

    expect(conv.isThinking).toBe(false)
    // The running turn's own streaming indicator must survive the cleanup.
    expect(conv.isStreaming).toBe(true)
    // The optimistic message was rolled back and the failure surfaced.
    expect(conv.messages.some(m => m.content === 'follow-up')).toBe(false)
    expect(conv.messages.some(m => m.isError)).toBe(true)
  })

  it('keeps the running turn indicator when injecting into a thinking turn', async () => {
    const { wrapper, conv } = await mountPanel()
    conv.startThinking('c-1')
    expect(conv.isThinking).toBe(true)

    await submitFailingSend(wrapper)

    // The flag belonged to the still-running turn — it must not be wiped.
    expect(conv.isThinking).toBe(true)
    expect(conv.messages.some(m => m.isError)).toBe(true)
  })

  it('leaves no thinking residue on a failed fresh (non-injection) send', async () => {
    const { wrapper, conv } = await mountPanel()
    expect(conv.isStreaming).toBe(false)
    expect(conv.isThinking).toBe(false)

    await submitFailingSend(wrapper)

    expect(conv.isThinking).toBe(false)
    expect(conv.isStreaming).toBe(false)
    expect(conv.messages.some(m => m.isError)).toBe(true)
  })
})
