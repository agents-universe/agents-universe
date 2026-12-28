<template>
  <div class="conversation-notice" :class="`notice-${notice.action}`" role="status">
    <span class="notice-icon" aria-hidden="true">{{ icon }}</span>
    <span class="notice-text">{{ notice.text }}</span>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { ContinuationNotice } from '@/types'

const props = defineProps<{ notice: ContinuationNotice }>()

const icon = computed(() => {
  if (props.notice.action !== 'started') {
    return props.notice.action === 'completed' ? '✓' : props.notice.action === 'failed' ? '✗' : '■'
  }
  return props.notice.kind === 'goal' ? '◎' : '↻'
})
</script>

<style scoped>
.conversation-notice {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  margin: 6px auto;
  padding: 4px 14px;
  max-width: 85%;
  width: fit-content;
  border-radius: 999px;
  background: var(--bg-tertiary, #22222a);
  border: 1px solid var(--border-color, #2a2a32);
  font-size: 12px;
  line-height: 1.5;
  color: var(--text-secondary, #9ca3af);
  text-align: center;
  word-break: break-word;
}

.conversation-notice.notice-started {
  color: var(--text-primary, #e5e7eb);
}

.conversation-notice.notice-completed {
  border-color: #34d39966;
  color: #34d399;
}

.conversation-notice.notice-failed {
  border-color: #ef444466;
  color: #ef4444;
}

.notice-icon {
  flex: none;
  font-weight: 700;
}
</style>
