<template>
  <div v-if="continuation && continuation.status === 'active'" class="continuation-bar">
    <span class="continuation-bar-dot" :class="`dot-${continuation.kind}`" />
    <span class="continuation-bar-text">
      {{
        continuation.kind === 'goal'
          ? t('continuation.barGoal', { n: continuation.iterations_done, max: continuation.max_iterations })
          : t('continuation.barLoop', { n: continuation.iterations_done, max: continuation.max_iterations })
      }}
    </span>
    <span v-if="continuation.interval_seconds" class="continuation-bar-pace">
      {{ t('continuation.everyInterval', { interval: formatInterval(continuation.interval_seconds) }) }}
    </span>
    <button class="continuation-bar-stop" :disabled="stopping" @click="handleStop">
      {{ t('continuation.stop') }}
    </button>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { useConversationStore } from '@/stores/conversation'
import { conversationsApi } from '@/api/conversations'

const { t } = useI18n()
const convStore = useConversationStore()
const stopping = ref(false)

const continuation = computed(() => convStore.continuation)

function formatInterval(seconds: number): string {
  if (seconds % 3600 === 0) return `${seconds / 3600}h`
  if (seconds % 60 === 0) return `${seconds / 60}m`
  return `${seconds}s`
}

async function handleStop() {
  const id = convStore.conversationId
  const kind = continuation.value?.kind
  if (!id || !kind || stopping.value) return
  stopping.value = true
  try {
    const payload = await conversationsApi.stopContinuation(id, kind)
    convStore.setContinuation(payload, id)
  } catch {
    // The status broadcast still settles the bar if this request fails.
  } finally {
    stopping.value = false
  }
}
</script>

<style scoped>
.continuation-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 14px;
  font-size: 12px;
  border-top: 1px solid var(--border-color, #2a2a32);
  background: var(--bg-secondary, #16161c);
  color: var(--text-secondary, #9ca3af);
}

.continuation-bar-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex: none;
}

.continuation-bar-dot.dot-loop {
  background: #3b82f6;
  animation: bar-pulse 1.4s ease-in-out infinite;
}

.continuation-bar-dot.dot-goal {
  background: #8b5cf6;
  animation: bar-pulse 1.4s ease-in-out infinite;
}

@keyframes bar-pulse {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.35; }
}

.continuation-bar-text {
  color: var(--text-primary, #e5e7eb);
}

.continuation-bar-pace {
  margin-left: auto;
}

.continuation-bar-stop {
  margin-left: auto;
  font-size: 12px;
  padding: 2px 10px;
  border-radius: 6px;
  border: 1px solid #ef4444;
  background: transparent;
  color: #ef4444;
  cursor: pointer;
}

.continuation-bar-pace + .continuation-bar-stop {
  margin-left: 0;
}

.continuation-bar-stop:hover:not(:disabled) {
  background: #ef4444;
  color: #fff;
}

.continuation-bar-stop:disabled {
  opacity: 0.5;
  cursor: default;
}
</style>
