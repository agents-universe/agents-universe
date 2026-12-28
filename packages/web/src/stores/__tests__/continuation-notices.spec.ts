import { describe, it, expect, beforeEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { useConversationStore } from '@/stores/conversation'
import ConversationNotice from '@/components/chat/ConversationNotice.vue'
import type { ContinuationState } from '@/types'

function frame(over: Partial<ContinuationState> = {}): ContinuationState {
  return {
    kind: 'loop',
    status: 'active',
    prompt: 'check deploy',
    interval_seconds: 300,
    max_iterations: 10,
    iterations_done: 0,
    last_run_at: null,
    next_run_at: null,
    started: true,
    ...over,
  }
}

describe('continuation chat notices', () => {
  let store: ReturnType<typeof useConversationStore>

  beforeEach(() => {
    setActivePinia(createPinia())
    store = useConversationStore()
    store.startConversation('c1')
  })

  it('echoes a start frame as a chat notice', () => {
    store.setContinuation(frame())
    expect(store.notices).toHaveLength(1)
    expect(store.notices[0].action).toBe('started')
    expect(store.notices[0].kind).toBe('loop')
    // zh-CN default locale: "循环已启动 · 每 5m · 最多 10 次：check deploy"
    expect(store.notices[0].text).toContain('循环已启动')
    expect(store.notices[0].text).toContain('每 5m')
    expect(store.notices[0].text).toContain('check deploy')
  })

  it('echoes a goal start with the goal text', () => {
    store.setContinuation(frame({ kind: 'goal', prompt: 'make it green', interval_seconds: null }))
    expect(store.notices).toHaveLength(1)
    expect(store.notices[0].text).toContain('目标已设定')
    expect(store.notices[0].text).toContain('make it green')
  })

  it('does not echo a restored row (GET/history load has no started flag)', () => {
    store.setContinuation(frame({ started: false }))
    expect(store.notices).toHaveLength(0)
  })

  it('echoes the active → stopped transition exactly once', () => {
    store.setContinuation(frame({ started: false })) // restored, active
    store.setContinuation(frame({ started: false, status: 'stopped', iterations_done: 3 }))
    expect(store.notices).toHaveLength(1)
    expect(store.notices[0].action).toBe('stopped')
    expect(store.notices[0].text).toContain('循环已停止')
    expect(store.notices[0].text).toContain('3')

    // Re-delivering the same terminal row must not double-print.
    store.setContinuation(frame({ started: false, status: 'stopped', iterations_done: 3 }))
    expect(store.notices).toHaveLength(1)
  })

  it('merges the partial mark_goal_complete frame and echoes completion', () => {
    store.setContinuation(frame({ kind: 'goal', prompt: 'make it green', interval_seconds: null }))
    expect(store.notices).toHaveLength(1) // start only so far

    store.setContinuation({ type: 'goal_status', status: 'completed', summary: 'done' })
    expect(store.continuation?.status).toBe('completed')
    expect(store.continuation?.prompt).toBe('make it green') // partial merge keeps the row
    expect(store.notices).toHaveLength(2)
    expect(store.notices[1].action).toBe('completed')
    expect(store.notices[1].text).toContain('目标已完成')
  })

  it('never notices a null clear', () => {
    store.setContinuation(frame())
    store.setContinuation(null)
    expect(store.continuation).toBeNull()
    expect(store.notices).toHaveLength(1) // the start echo stays; clear adds nothing
  })
})

describe('ConversationNotice component', () => {
  it('renders the notice text with its action class', () => {
    const wrapper = mount(ConversationNotice, {
      props: {
        notice: {
          id: 'n1',
          kind: 'loop',
          action: 'started',
          text: '循环已启动 · 自适应节奏 · 最多 20 次：poll',
        },
      },
    })
    expect(wrapper.text()).toContain('循环已启动')
    expect(wrapper.classes()).toContain('notice-started')
    expect(wrapper.find('.notice-icon').exists()).toBe(true)
  })
})
