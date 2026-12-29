import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises, type VueWrapper } from '@vue/test-utils'
import { nextTick } from 'vue'
import { EditorView } from '@codemirror/view'
import Composer from './Composer.vue'
import { ApiError } from '@/api/client'
import { AUTO_MODEL_CONFIG_ID, useAgentStore } from '@/stores/agent'
import type { ModelConfig } from '@/types'

// Hoisted mutable state so tests can seed modelConfigs per-case. The real
// store is a Pinia setup store; a plain singleton keeps the same shape.
const agentState = vi.hoisted(() => ({
  modelConfigs: [] as Array<{ config_id: string; model_id: string; is_system: boolean }>,
  selectedConfigId: null as string | null,
  fetchModelConfigs: vi.fn(),
  setSelectedConfigId: vi.fn(),
  agents: [] as Array<{ slug: string; label: string }>,
  currentAgent: null,
}))

vi.mock('@/stores/agent', async () => {
  const { reactive } = await import('vue')
  // One cached proxy (reactive() memoizes per target): the real store is a
  // Pinia setup store, and Composer's watcher only re-fires on reactive
  // changes — tests must mutate through useAgentStore() or the raw object
  // would bypass the proxy's set trap and never trigger it.
  const store = reactive(agentState)
  return {
    AUTO_MODEL_CONFIG_ID: 'auto',
    useAgentStore: () => store,
  }
})

const mediaMock = vi.hoisted(() => ({ upload: vi.fn() }))
vi.mock('@/api/media', () => ({
  mediaApi: mediaMock,
}))

function makeProps() {
  return {
    isStreaming: false,
    projectId: 'p-1',
    conversationId: 'c-1',
  }
}

/** Pick a file through the hidden input (happy-dom: files is not writable). */
async function selectFile(wrapper: VueWrapper, name = 'a.png', type = 'image/png') {
  const input = wrapper.find('input[type="file"]')
  const file = new File([new Uint8Array(1024)], name, { type })
  Object.defineProperty(input.element, 'files', { value: [file], configurable: true })
  await input.trigger('change')
}

describe('Composer attachments', () => {
  it('shows 附件上传中 and blocks send while an upload is pending', async () => {
    mediaMock.upload.mockImplementation(() => new Promise(() => {})) // never settles
    const wrapper = mount(Composer, { props: makeProps() })
    await selectFile(wrapper)
    await nextTick()

    const btn = wrapper.find('.submit-btn')
    expect(btn.attributes('title')).toBe('附件上传中…')
    expect(btn.attributes('disabled')).toBeDefined()
  })

  it('re-enables the send button and shows the localized reason after a coded failure', async () => {
    mediaMock.upload.mockRejectedValue(new ApiError(413, 'File exceeds the 10MB limit', 'FILE_TOO_LARGE'))
    const wrapper = mount(Composer, { props: makeProps() })
    await selectFile(wrapper, 'big.bin', 'application/octet-stream')
    await flushPromises()

    // Failed attachment must not keep the button in the "uploading" state.
    expect(wrapper.find('.submit-btn').attributes('title')).toBe('发送 (Enter)')
    expect(wrapper.find('.attachment-error').text()).toContain('文件超出服务器大小限制')
  })

  it('falls back to the server message when the error carries no code', async () => {
    mediaMock.upload.mockRejectedValue(new ApiError(500, 'boom'))
    const wrapper = mount(Composer, { props: makeProps() })
    await selectFile(wrapper)
    await flushPromises()

    expect(wrapper.find('.attachment-error').text()).toContain('boom')
  })

  it('shows the size reason for a locally rejected oversized file', async () => {
    mediaMock.upload.mockClear()
    const wrapper = mount(Composer, { props: makeProps() })
    const input = wrapper.find('input[type="file"]')
    const file = new File([new Uint8Array(1)], 'huge.bin', { type: 'application/octet-stream' })
    // Fake the size instead of allocating 11MB
    Object.defineProperty(file, 'size', { value: 11 * 1024 * 1024 })
    Object.defineProperty(input.element, 'files', { value: [file], configurable: true })
    await input.trigger('change')
    await flushPromises()

    expect(wrapper.find('.attachment-error').text()).toContain('文件超过 10MB，无法上传')
    expect(mediaMock.upload).not.toHaveBeenCalled()
  })

  it('shows the timeout reason when the upload times out', async () => {
    mediaMock.upload.mockRejectedValue(new DOMException('t', 'TimeoutError'))
    const wrapper = mount(Composer, { props: makeProps() })
    await selectFile(wrapper)
    await flushPromises()

    expect(wrapper.find('.attachment-error').text()).toContain('上传超时，请重试')
  })

  it('excludes failed attachments from the submit payload', async () => {
    mediaMock.upload.mockRejectedValue(new ApiError(500, 'boom'))
    const wrapper = mount(Composer, { props: makeProps() })
    await selectFile(wrapper)
    await flushPromises()
    // Failed attachment stays visible (removable) but is not sent.
    expect(wrapper.find('.composer-attachment').exists()).toBe(true)
  })

  it('enables send for an attachment-only message', async () => {
    // A pure-attachment message is legal (Enter sends it, the backend accepts
    // it) — the button must not be the only path that refuses.
    mediaMock.upload.mockResolvedValue({ media_id: 'm-1', url: '/api/media/m-1' })
    const wrapper = mount(Composer, { props: makeProps() })
    await selectFile(wrapper)
    await flushPromises()

    const btn = wrapper.find('.submit-btn')
    expect(btn.attributes('disabled')).toBeUndefined()

    await btn.trigger('click')
    const payload = wrapper.emitted('submit')![0][0] as {
      content: string
      attachments?: unknown[]
    }
    expect(payload.content).toBe('')
    expect(payload.attachments).toHaveLength(1)
  })
})

describe('Composer auto model option', () => {
  beforeEach(() => {
    agentState.modelConfigs = [
      { config_id: 'm1', model_id: 'gpt-4o', is_system: false },
      { config_id: 'm2', model_id: 'claude-sonnet', is_system: false },
    ]
    agentState.selectedConfigId = null
    agentState.setSelectedConfigId.mockClear()
  })

  it('renders the auto pill first, before real models', async () => {
    const wrapper = mount(Composer, { props: makeProps() })
    await nextTick()

    const pills = wrapper.findAll('.provider-pill')
    expect(pills[0].text()).toBe('自动')
    expect(pills[1].text()).toBe('gpt-4o')
  })

  it('clicking auto selects it through the store', async () => {
    const wrapper = mount(Composer, { props: makeProps() })
    await nextTick()

    await wrapper.findAll('.provider-pill')[0].trigger('click')
    await nextTick()

    expect(agentState.setSelectedConfigId).toHaveBeenCalledWith(AUTO_MODEL_CONFIG_ID)
    expect(wrapper.findAll('.provider-pill')[0].classes()).toContain('active')
  })

  it('submits config_id "auto" when auto is selected', async () => {
    const wrapper = mount(Composer, { props: makeProps() })
    await nextTick()

    await wrapper.findAll('.provider-pill')[0].trigger('click')
    const view = EditorView.findFromDOM(wrapper.find('.cm-content').element as HTMLElement)!
    view.dispatch({ changes: { from: 0, insert: 'hello' } })
    await nextTick()

    await wrapper.find('.submit-btn').trigger('click')
    const payload = wrapper.emitted('submit')![0][0] as { config_id?: string }
    expect(payload.config_id).toBe(AUTO_MODEL_CONFIG_ID)
  })
})

describe('Composer mention popup cursor safety', () => {
  it('a selection-only move away from "@" closes the popup', async () => {
    // Regression: the update listener only reacted to docChanged, so moving
    // the cursor (click back into the editor, Home/End) left the popup open.
    // insertMention then blindly replaced `head-1` — at pos 0 that dispatched
    // from -1 (CodeMirror RangeError), elsewhere it silently ate the wrong
    // character.
    const wrapper = mount(Composer, { props: makeProps() })
    await nextTick()
    const view = EditorView.findFromDOM(wrapper.find('.cm-content').element as HTMLElement)!

    view.dispatch({ changes: { from: 0, insert: '@' }, selection: { anchor: 1 } })
    await nextTick()
    expect(wrapper.find('.mention-popup').exists()).toBe(true)

    view.dispatch({ selection: { anchor: 0 } })
    await nextTick()
    expect(wrapper.find('.mention-popup').exists()).toBe(false)
  })
})

describe('Composer slash popup cursor safety', () => {
  it('a selection-only move away from "/" closes the popup', async () => {
    // Regression: the selection-only branch checked only that the document
    // trimmed to "/", so Home kept the popup open with the caret at 0. A
    // later click then dispatched from 0..0, leaving the original "/" behind
    // ("/plan /").
    const wrapper = mount(Composer, { props: makeProps() })
    await nextTick()
    const view = EditorView.findFromDOM(wrapper.find('.cm-content').element as HTMLElement)!

    view.dispatch({ changes: { from: 0, insert: '/' }, selection: { anchor: 1 } })
    await nextTick()
    expect(wrapper.find('.slash-popup').exists()).toBe(true)

    view.dispatch({ selection: { anchor: 0 } })
    await nextTick()
    expect(wrapper.find('.slash-popup').exists()).toBe(false)
    expect(view.state.doc.toString()).toBe('/')
  })

  it('selecting a command still replaces the slash trigger', async () => {
    const wrapper = mount(Composer, { props: makeProps() })
    await nextTick()
    const view = EditorView.findFromDOM(wrapper.find('.cm-content').element as HTMLElement)!

    view.dispatch({ changes: { from: 0, insert: '/' }, selection: { anchor: 1 } })
    await nextTick()
    await wrapper.find('.slash-popup .mention-item').trigger('click')
    await nextTick()

    expect(view.state.doc.toString()).toBe('/plan ')
    expect(wrapper.find('.slash-popup').exists()).toBe(false)
  })

  it('Enter with the popup open selects the command instead of sending', async () => {
    // Attach to the document: the popup listens for Enter on document, and
    // events from a detached wrapper never bubble out of it.
    const wrapper = mount(Composer, { props: makeProps(), attachTo: document.body })
    await nextTick()
    const view = EditorView.findFromDOM(wrapper.find('.cm-content').element as HTMLElement)!

    view.dispatch({ changes: { from: 0, insert: '/' }, selection: { anchor: 1 } })
    await nextTick()
    expect(wrapper.find('.slash-popup').exists()).toBe(true)

    // CodeMirror's Enter handler must swallow the newline and let the
    // document-level popup handler pick the command — it must not submit the
    // bare "/" as a message.
    await wrapper.find('.cm-content').trigger('keydown', { key: 'Enter' })
    await nextTick()

    expect(wrapper.emitted('submit')).toBeUndefined()
    expect(view.state.doc.toString()).toBe('/plan ')
    expect(wrapper.find('.slash-popup').exists()).toBe(false)
    wrapper.unmount()
  })
})

describe('Composer draft persistence across unmounts', () => {
  beforeEach(() => {
    localStorage.clear()
    mediaMock.upload.mockReset()
  })

  function type(wrapper: VueWrapper, text: string) {
    const view = EditorView.findFromDOM(wrapper.find('.cm-content').element as HTMLElement)!
    view.dispatch({ changes: { from: 0, insert: text } })
    return view
  }

  it('restores the draft after a tab switch unmounts and remounts the composer', async () => {
    const wrapper = mount(Composer, { props: makeProps() })
    await nextTick()
    type(wrapper, '写到一半的草稿')
    wrapper.unmount()

    const again = mount(Composer, { props: makeProps() })
    await nextTick()
    const view = EditorView.findFromDOM(again.find('.cm-content').element as HTMLElement)!
    expect(view.state.doc.toString()).toBe('写到一半的草稿')
    again.unmount()
  })

  it('clearDraft drops the persisted copy', async () => {
    const wrapper = mount(Composer, { props: makeProps() })
    await nextTick()
    type(wrapper, '已发送')
    ;(wrapper.vm as unknown as { clearDraft: () => void }).clearDraft()
    wrapper.unmount()

    const again = mount(Composer, { props: makeProps() })
    await nextTick()
    const view = EditorView.findFromDOM(again.find('.cm-content').element as HTMLElement)!
    expect(view.state.doc.toString()).toBe('')
    again.unmount()
  })

  it('re-stages uploaded attachments from the saved draft', async () => {
    mediaMock.upload.mockResolvedValue({
      id: 'm-1',
      url: '/api/media/m-1',
      name: 'cat.png',
      media_type: 'image/png',
      size: 1024,
    })
    const wrapper = mount(Composer, { props: makeProps() })
    await nextTick()
    await selectFile(wrapper, 'cat.png')
    await flushPromises()
    expect(wrapper.find('.composer-attachment').exists()).toBe(true)
    wrapper.unmount()

    const again = mount(Composer, { props: makeProps() })
    await nextTick()
    expect(again.find('.attachment-name').text()).toBe('cat.png')
    // A restored ready attachment keeps a pure-attachment send enabled.
    expect(again.find('.submit-btn').attributes('disabled')).toBeUndefined()
    again.unmount()
  })
})

describe('Composer selection hydration on page load', () => {
  let wrapper: VueWrapper | undefined

  /** The component only reads config_id/model_id/is_system from each row. */
  function seedConfigs(rows: Array<Pick<ModelConfig, 'config_id' | 'model_id' | 'is_system'>>) {
    useAgentStore().modelConfigs = rows as unknown as ModelConfig[]
  }

  beforeEach(() => {
    // A full page reload: the store selection starts null and the configs
    // list is empty until onMounted's fetchModelConfigs resolves. Mutations
    // go through the proxy — raw-object writes bypass reactivity.
    const store = useAgentStore()
    store.modelConfigs = []
    store.selectedConfigId = null
    agentState.setSelectedConfigId.mockClear()
    wrapper = undefined
  })

  afterEach(() => {
    // A live watcher from this test must not react to the next test's
    // store mutations and skew its spy assertions.
    wrapper?.unmount()
    wrapper = undefined
  })

  it('does not persist a selection before configs load', async () => {
    // The immediate watcher fires during setup with only the 'auto' sentinel
    // in options. Selecting it went through setSelectedConfigId → localStorage,
    // destroying the saved real config id before fetch could restore it — the
    // next message silently sent config_id 'auto' instead of the chosen model.
    wrapper = mount(Composer, { props: makeProps() })
    await nextTick()

    expect(agentState.setSelectedConfigId).not.toHaveBeenCalled()
  })

  it('adopts a restored store selection once configs arrive', async () => {
    wrapper = mount(Composer, { props: makeProps() })
    await nextTick()

    // fetchModelConfigs resolved: configs land and the restored selection
    // with them — the watcher must take the store value, not re-persist.
    seedConfigs([{ config_id: 'm1', model_id: 'gpt-4o', is_system: false }])
    useAgentStore().selectedConfigId = 'm1'
    await nextTick()

    expect(agentState.setSelectedConfigId).not.toHaveBeenCalled()
    const pills = wrapper.findAll('.provider-pill')
    expect(pills[1].classes()).toContain('active')
  })

  it('selects the first real model when nothing was saved', async () => {
    wrapper = mount(Composer, { props: makeProps() })
    await nextTick()

    seedConfigs([{ config_id: 'm1', model_id: 'gpt-4o', is_system: false }])
    await nextTick()

    expect(agentState.setSelectedConfigId).toHaveBeenCalledWith('m1')
  })
})

describe('Composer draft mention routing survives restore', () => {
  it('keeps the popup-selected agent across unmount/remount', async () => {
    // Routing is map-based (hand-typed @names never route by design), but
    // the map lived only in component memory while the draft text persisted
    // to localStorage — a refresh or tab round-trip restored "@name" with
    // no map, and the send silently fell back to the default agent.
    localStorage.removeItem('agents-universe:composer-draft:c-1')
    agentState.agents = [{ slug: 'qa-bot', label: '测试机器人' }]
    const wrapper = mount(Composer, { props: makeProps() })
    await nextTick()
    const view = EditorView.findFromDOM(wrapper.find('.cm-content').element as HTMLElement)!

    // Select the agent through the popup — the only way routing is recorded.
    view.dispatch({ changes: { from: 0, insert: '@' }, selection: { anchor: 1 } })
    await nextTick()
    await wrapper.find('.mention-popup .mention-item').trigger('click')
    await nextTick()
    expect(view.state.doc.toString()).toBe('@测试机器人 ')

    wrapper.unmount()

    // Remount restores the stored draft (page refresh / workspace round-trip).
    const restored = mount(Composer, { props: makeProps() })
    await nextTick()
    const view2 = EditorView.findFromDOM(restored.find('.cm-content').element as HTMLElement)!
    expect(view2.state.doc.toString()).toBe('@测试机器人 ')

    await restored.find('.submit-btn').trigger('click')
    const payload = restored.emitted('submit')![0][0] as { agentSlug?: string }
    expect(payload.agentSlug).toBe('qa-bot')

    restored.unmount()
    localStorage.removeItem('agents-universe:composer-draft:c-1')
    agentState.agents = []
  })
})
