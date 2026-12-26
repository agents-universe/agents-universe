/**
 * Name-matched context-window inference for user model configs.
 *
 * Best-effort default for the Settings → AI Models context-window field: the
 * provider would use this value at runtime when the config leaves the field
 * empty. Matching the same naming conventions as the Python originals:
 *   packages/agent-core/src/agent_core/providers/{openai,anthropic_claude,google_gemini}.py
 *   (_context_window) and packages/agent-core/src/agent_core/providers/registry.py
 *   (default_context_window) — keep all four in sync. Unrecognized models get
 *   the provider's conservative fallback, not null: unlike tier routing, a
 *   window is always needed for the compression budget.
 */

const OPENAI_FALLBACK = 128_000

/** Same table as openai.py::_context_window (shared by openai + azure_openai). */
function openaiWindow(modelId: string): number {
  const m = modelId.toLowerCase()
  // Mirrors openai.py::_gpt_version: gpt-N[.M] with major in 5-9 (the window
  // keeps Azure's "gpt-35-turbo" GPT-3.5 deployment names out).
  const gptVer = /gpt-(\d+)(?:\.(\d+))?/.exec(m)
  if (gptVer) {
    const major = Number(gptVer[1])
    if (major >= 5 && major <= 9) {
      const minor = gptVer[2] ? Number(gptVer[2]) : 0
      // gpt-5.6 and the gpt-6 family share 922k; gpt-5.0-5.5 keep 1M.
      return major > 5 || minor >= 6 ? 922_000 : 1_000_000
    }
  }
  if (['o1', 'o2', 'o3', 'o4'].some((p) => m.startsWith(p))) return 200_000
  // GLM-5.3 is the flagship (1M context); earlier GLM lines get the fallback.
  // Version-tuple compare, not parseFloat: "5.3.1" is not a number and
  // parseFloat would rank 5.10 below 5.3.
  const glmVer = /^glm[-_]?(\d+(?:\.\d+)*)/.exec(m)
  if (glmVer) {
    const parts = glmVer[1].split('.').map(Number)
    if (parts[0] > 5 || (parts[0] === 5 && parts[1] >= 3)) return 1_000_000
  }
  if (m.includes('gemini')) return 1_000_000
  return OPENAI_FALLBACK
}

/** Same table as anthropic_claude.py::_context_window. */
function anthropicWindow(modelId: string): number {
  const m = modelId.toLowerCase()
  const flagship = [
    'claude-fable-5',
    'claude-mythos-5',
    'claude-opus-5',
    'claude-opus-4-',
    'claude-sonnet-5',
    'claude-sonnet-4-6',
  ]
  if (flagship.some((name) => m.includes(name))) return 1_000_000
  return 200_000
}

/** Same table as google_gemini.py::_context_window. */
function geminiWindow(modelId: string): number {
  if (modelId.toLowerCase().includes('ultra')) return 32_768
  return 1_048_576
}

export function inferContextWindow(provider: string, modelId: string): number {
  if (provider === 'anthropic') return anthropicWindow(modelId)
  if (provider === 'google_gemini') return geminiWindow(modelId)
  return openaiWindow(modelId) // openai + azure_openai
}
