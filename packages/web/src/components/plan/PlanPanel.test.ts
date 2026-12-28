import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { useConversationStore } from '@/stores/conversation'
import PlanPanel from './PlanPanel.vue'
import type { ContinuationState } from '@/types'

const api = vi.hoisted(() => ({
  getContinuation: vi.fn(),
  getTasks: vi.fn(),
  stopContinuation: vi.fn(),
}))
vi.mock('@/api/conversations', () => ({ conversationsApi: api }))

function makeContinuation(over: Partial<ContinuationState> = {}): ContinuationState {
  return {
    kind: 'loop',
    status: 'active',
    prompt: 'check deploy status',
    interval_seconds: 300,
    max_iterations: 10,
    iterations_done: 3,
    last_run_at: '2026-12-28T00:00:00Z',
    next_run_at: '2026-12-28T00:05:00Z',
    ...over,
  }
}

describe('PlanPanel', () => {
  let store: ReturnType<typeof useConversationStore>

  beforeEach(() => {
    setActivePinia(createPinia())
    store = useConversationStore()
    store.startConversation('c1')
    api.getContinuation.mockReset().mockResolvedValue(null)
    api.getTasks.mockReset().mockResolvedValue([])
    api.stopContinuation.mockReset().mockResolvedValue(
      makeContinuation({ status: 'stopped' }),
    )
  })

  it('shows the empty state when no continuation exists', async () => {
    const wrapper = mount(PlanPanel)
    await flushPromises()
    expect(wrapper.text()).toContain('暂无循环或目标')
    wrapper.unmount()
  })

  it('renders an active loop with iteration counts and a stop button', async () => {
    api.getContinuation.mockResolvedValue(makeContinuation())
    api.getTasks.mockResolvedValue([
      { task_id: 't1', title: 'first step', status: 'completed' },
      { task_id: 't2', title: 'second step', status: 'running' },
    ])
    const wrapper = mount(PlanPanel)
    await flushPromises()

    expect(wrapper.text()).toContain('循环')
    expect(wrapper.text()).toContain('check deploy status')
    expect(wrapper.text()).toContain('第 3 / 10 次')
    expect(wrapper.text()).toContain('每 5m')
    // checklist from GET /tasks
    expect(wrapper.text()).toContain('first step')
    expect(wrapper.text()).toContain('second step')

    wrapper.unmount()
  })

  it('stop button calls the REST endpoint and settles the card', async () => {
    api.getContinuation.mockResolvedValue(makeContinuation())
    const wrapper = mount(PlanPanel)
    await flushPromises()

    const stop = wrapper.find('button.continuation-stop')
    expect(stop.exists()).toBe(true)
    await stop.trigger('click')
    await flushPromises()

    expect(api.stopContinuation).toHaveBeenCalledWith('c1', 'loop')
    expect(store.continuation?.status).toBe('stopped')
    // Card stays visible (latest state), but the stop button is gone.
    expect(wrapper.find('button.continuation-stop').exists()).toBe(false)

    wrapper.unmount()
  })

  it('hides the stop button for a completed goal', async () => {
    api.getContinuation.mockResolvedValue(
      makeContinuation({
        kind: 'goal',
        status: 'completed',
        prompt: 'ship the release',
        interval_seconds: null,
      }),
    )
    const wrapper = mount(PlanPanel)
    await flushPromises()

    expect(wrapper.text()).toContain('目标')
    expect(wrapper.text()).toContain('ship the release')
    expect(wrapper.text()).toContain('已完成')
    expect(wrapper.find('button.continuation-stop').exists()).toBe(false)

    wrapper.unmount()
  })

  it('merges a partial goal_status frame from mark_goal_complete', async () => {
    api.getContinuation.mockResolvedValue(
      makeContinuation({ kind: 'goal', prompt: 'make it green', interval_seconds: null }),
    )
    const wrapper = mount(PlanPanel)
    await flushPromises()

    // The tool frame carries only status (+ summary) — the store must keep
    // prompt/counts instead of wiping them.
    store.setContinuation({ type: 'goal_status', status: 'completed', summary: 'done' })
    await flushPromises()

    expect(store.continuation?.status).toBe('completed')
    expect(store.continuation?.prompt).toBe('make it green')
    expect(store.continuation?.iterations_done).toBe(3)

    wrapper.unmount()
  })
})
