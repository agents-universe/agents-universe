import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { useConversationStore } from '@/stores/conversation'
import ContinuationBar from './ContinuationBar.vue'
import type { ContinuationState } from '@/types'

const api = vi.hoisted(() => ({
  stopContinuation: vi.fn(),
}))
vi.mock('@/api/conversations', () => ({ conversationsApi: api }))

function makeContinuation(over: Partial<ContinuationState> = {}): ContinuationState {
  return {
    kind: 'loop',
    status: 'active',
    prompt: 'poll the build',
    interval_seconds: 60,
    max_iterations: 5,
    iterations_done: 2,
    last_run_at: null,
    next_run_at: null,
    ...over,
  }
}

describe('ContinuationBar', () => {
  let store: ReturnType<typeof useConversationStore>

  beforeEach(() => {
    setActivePinia(createPinia())
    store = useConversationStore()
    store.startConversation('c1')
    api.stopContinuation.mockReset().mockResolvedValue(makeContinuation({ status: 'stopped' }))
  })

  it('renders nothing without an active continuation', () => {
    const wrapper = mount(ContinuationBar)
    expect(wrapper.find('.continuation-bar').exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows loop progress and stops via REST', async () => {
    store.setContinuation(makeContinuation())
    const wrapper = mount(ContinuationBar)

    expect(wrapper.text()).toContain('循环运行中 · 第 2/5 次')
    expect(wrapper.text()).toContain('每 1m')

    await wrapper.find('button').trigger('click')
    await flushPromises()

    expect(api.stopContinuation).toHaveBeenCalledWith('c1', 'loop')
    expect(wrapper.find('.continuation-bar').exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows goal progress for an active goal', () => {
    store.setContinuation(makeContinuation({ kind: 'goal', interval_seconds: null }))
    const wrapper = mount(ContinuationBar)
    expect(wrapper.text()).toContain('目标推进中 · 第 2/5 步')
    wrapper.unmount()
  })
})
