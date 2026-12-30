<template>
  <div class="memory-section">
    <div class="section-label">
      {{ t('memoryPanels.personal') }}
      <button class="icon-btn" :title="t('memoryPanels.addTitle')" @click="showAdd = true"><Plus :size="14" /></button>
    </div>

    <p class="hint">{{ t('memoryPanels.personalHint') }}</p>

    <div v-if="showAdd" class="memory-add-form">
      <textarea v-model="newContent" class="input memory-textarea" :placeholder="t('memoryPanels.memoryPlaceholder')" rows="3" />
      <input v-model="newTags" class="input" :placeholder="t('memoryPanels.tagsPlaceholder')" />
      <div class="memory-add-actions">
        <button class="btn-ghost" @click="showAdd = false">{{ t('common.cancel') }}</button>
        <button class="btn-primary" :disabled="saving || !newContent.trim()" @click="addMemory">{{ t('common.save') }}</button>
      </div>
    </div>

    <div v-if="error" class="memory-error">{{ error }}</div>
    <div v-if="!memoryStore.personalMemories.length" class="memory-empty empty-state">
      <span class="empty-state-icon"><Brain :size="16" /></span>
      <span>{{ t('memoryPanels.noPersonal') }}</span>
    </div>
    <div
      v-for="mem in memoryStore.personalMemories"
      :key="mem.memory_id"
      class="personal-memory-item"
    >
      <p class="personal-memory-content">{{ mem.content }}</p>
      <div class="personal-memory-meta">
        <span v-for="tag in mem.tags" :key="tag" class="memory-tag">{{ tag }}</span>
        <button class="icon-btn memory-archive" :title="t('memoryPanels.archiveTitle')" @click="archive(mem.memory_id)"><Trash2 :size="14" /></button>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { Brain, Plus, Trash2 } from 'lucide-vue-next'
import { useMemoryStore } from '@/stores/memory'
import { useProjectStore } from '@/stores/project'
import { memoriesApi } from '@/api/memories'

const { t } = useI18n()
const memoryStore = useMemoryStore()
const projectStore = useProjectStore()

const showAdd = ref(false)
const newContent = ref('')
const newTags = ref('')
const error = ref<string | null>(null)
const saving = ref(false)

async function addMemory() {
  const pid = projectStore.currentProject?.project_id
  // The content stays in the form until the request resolves, so a second
  // click used to POST the same memory again.
  if (saving.value || !pid || !newContent.value.trim()) return
  saving.value = true
  const tags = newTags.value.split(',').map((t) => t.trim()).filter(Boolean)
  try {
    const mem = await memoriesApi.createPersonal(pid, newContent.value.trim(), tags)
    // the request was for the project at call time — if the user
    // switched projects while it was in flight, the response must not leak
    // into the new project's list.
    if (projectStore.currentProject?.project_id !== pid) return
    memoryStore.addPersonalMemory(mem)
    newContent.value = ''
    newTags.value = ''
    showAdd.value = false
    error.value = null
  } catch (e) {
    error.value = e instanceof Error ? e.message : t('memoryPanels.addMemoryFailed')
    console.error('Failed to add memory', e)
  } finally {
    saving.value = false
  }
}

async function archive(id: string) {
  const pid = projectStore.currentProject?.project_id
  if (!pid) return
  try {
    await memoriesApi.archivePersonal(pid, id)
    memoryStore.archivePersonalMemory(id)
    error.value = null
  } catch (e) {
    error.value = e instanceof Error ? e.message : t('memoryPanels.archiveFailed')
    console.error('Failed to archive memory', e)
  }
}
</script>

<style scoped>
.hint {
  font-size: 0.72rem;
  color: var(--color-text-muted);
  margin: 0 0 0.5rem;
  line-height: 1.4;
}
.memory-error {
  font-size: 0.78rem;
  color: var(--color-danger, #e53e3e);
  padding: 0.5rem 0;
  text-align: center;
}
</style>
