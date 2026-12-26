import { describe, it, expect } from 'vitest'
import { inferContextWindow } from './contextWindow'

/**
 * Keep in sync with the Python original tests in
 * packages/agent-core/tests/test_context_window_override.py.
 */
describe('inferContextWindow — OpenAI table', () => {
  it('maps gpt generations to their real input windows', () => {
    // gpt-5.6 and the whole gpt-6 family cap at 922k input.
    expect(inferContextWindow('openai', 'gpt-6-luna')).toBe(922_000)
    expect(inferContextWindow('openai', 'gpt-6.3-astra')).toBe(922_000)
    expect(inferContextWindow('openai', 'gpt-5.6-sol')).toBe(922_000)
    // gpt-5.0-5.5 keep the 1M name-match.
    expect(inferContextWindow('openai', 'gpt-5.4')).toBe(1_000_000)
    expect(inferContextWindow('openai', 'gpt-5.2')).toBe(1_000_000)
    // Pre-gpt-5 falls to the conservative fallback.
    expect(inferContextWindow('openai', 'gpt-4o')).toBe(128_000)
    // Azure's GPT-3.5 deployment names must not parse as gpt-35 → 922k.
    expect(inferContextWindow('openai', 'gpt-35-turbo')).toBe(128_000)
    // azure_openai shares the OpenAI table.
    expect(inferContextWindow('azure_openai', 'gpt-6-luna')).toBe(922_000)
  })
})
