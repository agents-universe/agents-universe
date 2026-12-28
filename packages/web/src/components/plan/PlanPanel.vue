<template>
  <div class="plan-panel">
    <!-- Active / latest continuation: goal first, then loop -->
    <div
      v-if="continuation"
      class="continuation-card"
      :class="`continuation-${continuation.kind}`"
    >
      <div class="continuation-header">
        <span class="continuation-kind">
          {{ continuation.kind === 'goal' ? t('continuation.goalTitle') : t('continuation.loopTitle') }}
        </span>
        <span class="continuation-status" :class="`status-${continuation.status}`">
          {{ statusLabel }}
        </span>
        <button
          v-if="continuation.status === 'active'"
          class="continuation-stop"
          @click="handleStop"
          :disabled="stopping"
        >
          {{ t('continuation.stop') }}
        </button>
      </div>
      <div class="continuation-prompt" :title="continuation.prompt">
        <span class="continuation-prompt-label">
          {{ continuation.kind === 'goal' ? t('continuation.goalLabel') : t('continuation.promptLabel') }}
        </span>
        {{ continuation.prompt }}
      </div>
      <div class="continuation-meta">
        <span>
          {{ t('continuation.iteration', { n: continuation.iterations_done, max: continuation.max_iterations }) }}
        </span>
        <span v-if="continuation.interval_seconds">
          {{ t('continuation.everyInterval', { interval: formatInterval(continuation.interval_seconds) }) }}
        </span>
        <span v-else-if="continuation.kind === 'loop' && continuation.status === 'active'">
          {{ t('continuation.autoPace') }}
        </span>
        <span v-if="continuation.next_run_at && continuation.status === 'active'">
          {{ t('continuation.nextRun', { time: formatTime(continuation.next_run_at) }) }}
        </span>
      </div>
    </div>
    <div v-else class="continuation-empty">
      <div class="continuation-empty-title">{{ t('continuation.none') }}</div>
      <div class="continuation-empty-hint">{{ t('continuation.noneHint') }}</div>
    </div>

    <!-- Latest task-plan checklist (plan_task pipeline, GET /tasks) -->
    <div class="plan-tasks">
      <div class="plan-tasks-header">
        <span class="plan-tasks-title">{{ t('taskPlan.title') }}</span>
        <span v-if="tasks.length" class="plan-tasks-progress">
          {{ completedCount }}/{{ tasks.length }}
        </span>
      </div>
      <div v-if="!tasks.length" class="plan-tasks-empty">—</div>
      <div
        v-for="task in tasks"
        :key="task.id"
        class="plan-task-item"
        :class="`plan-task-${task.status}`"
      >
        <span class="plan-task-icon" :class="`icon-${task.status}`" />
        <span class="plan-task-title">{{ task.title }}</span>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { useConversationStore } from '@/stores/conversation'
import { conversationsApi } from '@/api/conversations'
import type { ContinuationStatus } from '@/types'

const { t } = useI18n()
const convStore = useConversationStore()
const stopping = ref(false)

const continuation = computed(() => convStore.continuation)
const tasks = computed(() => convStore.tasks)
const completedCount = computed(() =>
  tasks.value.filter((task) => task.status === 'completed').length,
)

const statusLabel = computed(() => {
  const status = continuation.value?.status as ContinuationStatus | undefined
  switch (status) {
    case 'active': return t('continuation.statusActive')
    case 'completed': return t('continuation.statusCompleted')
    case 'failed': return t('continuation.statusFailed')
    default: return t('continuation.statusStopped')
  }
})

function formatInterval(seconds: number): string {
  if (seconds % 3600 === 0) return `${seconds / 3600}h`
  if (seconds % 60 === 0) return `${seconds / 60}m`
  return `${seconds}s`
}

function formatTime(iso: string): string {
  const date = new Date(iso)
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleTimeString()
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
    // The status broadcast still settles the card if this request fails.
  } finally {
    stopping.value = false
  }
}

onMounted(async () => {
  const id = convStore.conversationId
  if (!id) return
  // WS-open reload usually beat us; fetch covers the pre-connect window and
  // a panel opened before the first loop_status frame arrives.
  try {
    const [continuationRow, taskRows] = await Promise.all([
      conversationsApi.getContinuation(id),
      conversationsApi.getTasks(id),
    ])
    if (convStore.conversationId !== id) return // conversation switched meanwhile
    convStore.setContinuation(continuationRow, id)
    convStore.setTasks(taskRows, id)
  } catch { /* panel shows the empty state; a later event/refetch fills it */ }
})
</script>

<style scoped>
.plan-panel {
  padding: 12px;
  display: flex;
  flex-direction: column;
  gap: 12px;
  overflow-y: auto;
  height: 100%;
  box-sizing: border-box;
}

.continuation-card {
  border: 1px solid var(--border-color, #2a2a32);
  border-radius: 8px;
  padding: 10px 12px;
  background: var(--bg-secondary, #16161c);
}

.continuation-card.continuation-goal {
  border-left: 3px solid #8b5cf6;
}

.continuation-card.continuation-loop {
  border-left: 3px solid #3b82f6;
}

.continuation-header {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
}

.continuation-kind {
  font-weight: 600;
  font-size: 13px;
}

.continuation-status {
  font-size: 11px;
  padding: 1px 8px;
  border-radius: 999px;
  background: var(--bg-tertiary, #22222a);
  color: var(--text-secondary, #9ca3af);
}

.continuation-status.status-active {
  color: #34d399;
}

.continuation-status.status-completed {
  color: #3b82f6;
}

.continuation-status.status-failed {
  color: #ef4444;
}

.continuation-stop {
  margin-left: auto;
  font-size: 12px;
  padding: 2px 10px;
  border-radius: 6px;
  border: 1px solid #ef4444;
  background: transparent;
  color: #ef4444;
  cursor: pointer;
}

.continuation-stop:hover:not(:disabled) {
  background: #ef4444;
  color: #fff;
}

.continuation-stop:disabled {
  opacity: 0.5;
  cursor: default;
}

.continuation-prompt {
  font-size: 13px;
  line-height: 1.5;
  word-break: break-word;
  display: -webkit-box;
  -webkit-line-clamp: 4;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.continuation-prompt-label {
  color: var(--text-secondary, #9ca3af);
  margin-right: 6px;
  font-size: 12px;
}

.continuation-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  margin-top: 8px;
  font-size: 11px;
  color: var(--text-secondary, #9ca3af);
}

.continuation-empty {
  border: 1px dashed var(--border-color, #2a2a32);
  border-radius: 8px;
  padding: 16px 12px;
  text-align: center;
}

.continuation-empty-title {
  font-size: 13px;
  color: var(--text-secondary, #9ca3af);
}

.continuation-empty-hint {
  font-size: 12px;
  color: var(--text-tertiary, #6b7280);
  margin-top: 4px;
}

.plan-tasks {
  border: 1px solid var(--border-color, #2a2a32);
  border-radius: 8px;
  padding: 10px 12px;
  background: var(--bg-secondary, #16161c);
}

.plan-tasks-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 6px;
}

.plan-tasks-title {
  font-weight: 600;
  font-size: 13px;
}

.plan-tasks-progress {
  font-size: 12px;
  color: var(--text-secondary, #9ca3af);
}

.plan-tasks-empty {
  font-size: 12px;
  color: var(--text-tertiary, #6b7280);
}

.plan-task-item {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 4px 0;
  font-size: 13px;
  line-height: 1.4;
}

.plan-task-title {
  word-break: break-word;
}

.plan-task-completed .plan-task-title {
  color: var(--text-secondary, #9ca3af);
  text-decoration: line-through;
}

.plan-task-failed .plan-task-title {
  color: #ef4444;
}

.plan-task-icon {
  flex: none;
  width: 14px;
  height: 14px;
  margin-top: 3px;
  border-radius: 50%;
  border: 2px solid var(--text-tertiary, #6b7280);
  box-sizing: border-box;
}

.plan-task-icon.icon-completed {
  border-color: #34d399;
  background: #34d399;
}

.plan-task-icon.icon-running {
  border-color: #3b82f6;
  border-top-color: transparent;
  animation: plan-spin 0.9s linear infinite;
}

.plan-task-icon.icon-failed {
  border-color: #ef4444;
  background: #ef4444;
}

.plan-task-icon.icon-skipped {
  border-color: #6b7280;
  background: #6b7280;
}

@keyframes plan-spin {
  to { transform: rotate(360deg); }
}
</style>
