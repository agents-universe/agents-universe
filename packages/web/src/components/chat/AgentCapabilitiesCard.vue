<template>
  <div v-if="agent" class="agent-capabilities-card">
    <div class="agent-capabilities-label">{{ agentName }}</div>
    <div v-if="agentDescription" class="agent-capabilities-desc">{{ agentDescription }}</div>
    <!-- Agent-authored prompts rendered raw via interpolation — never routed
         through t(), so @ { | in the strings stay inert (see locales.test.ts). -->
    <div v-if="starterPrompts.length" class="agent-capabilities-prompts">
      <div class="agent-capabilities-prompts-label">{{ t('agentCard.starterLabel') }}</div>
      <div class="agent-capabilities-chips">
        <button
          v-for="(prompt, i) in starterPrompts"
          :key="i"
          type="button"
          class="agent-capabilities-chip"
          @click="emit('apply-prompt', prompt)"
        >
          {{ prompt }}
        </button>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import { resolveLocalized, localizedText } from '@/utils/localize'
import type { AgentInfo } from '@/types'

const props = defineProps<{ agent: AgentInfo | null }>()
const emit = defineEmits<{ 'apply-prompt': [prompt: string] }>()

const { t } = useI18n()

const agentName = computed(() =>
  props.agent ? localizedText(props.agent.label, props.agent.i18n?.display_name) : '',
)
const agentDescription = computed(() =>
  props.agent ? localizedText(props.agent.description, props.agent.i18n?.description) : '',
)
const starterPrompts = computed(() => {
  const prompts = props.agent?.starter_prompts
  if (!prompts?.length) return []
  return resolveLocalized(prompts, props.agent?.i18n?.starter_prompts) ?? prompts
})
</script>

<style scoped>
/* Fresh-conversation landing block. Centered to match the "start chat" CTA
   rendered right below it (ChatPage .chat-empty); the description is capped so
   long agent intros stay readable instead of spanning the whole panel. */
.agent-capabilities-card {
  max-width: min(560px, 100%);
  width: 100%;
  text-align: center;
}

.agent-capabilities-label {
  font-size: var(--text-xl);
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--text-primary);
}

.agent-capabilities-desc {
  max-width: 520px;
  margin: 8px auto 0;
  font-size: var(--text-base);
  color: var(--text-secondary);
  line-height: 1.65;
}

.agent-capabilities-prompts {
  margin-top: 18px;
}

.agent-capabilities-prompts-label {
  font-size: var(--text-sm);
  color: var(--text-muted);
  margin-bottom: 10px;
}

.agent-capabilities-chips {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 8px;
}

.agent-capabilities-chip {
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-secondary);
  padding: 6px 14px;
  font-size: var(--text-base);
  line-height: 1.5;
  color: var(--text-secondary);
  text-align: left;
  cursor: pointer;
  transition: border-color var(--dur-base), background var(--dur-base), color var(--dur-base);
}

.agent-capabilities-chip:hover {
  border-color: var(--accent);
  background: var(--accent-dim);
  color: var(--text-primary);
}
</style>
