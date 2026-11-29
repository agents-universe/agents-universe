import { defineStore } from 'pinia'
import { ref } from 'vue'
import type { PersonalMemory, EpisodicMemory } from '@/types'

export const useMemoryStore = defineStore('memory', () => {
  const personalMemories = ref<PersonalMemory[]>([])
  const episodes = ref<EpisodicMemory[]>([])
  const refreshToken = ref(0)

  function setPersonalMemories(memories: PersonalMemory[]) {
    personalMemories.value = memories
  }

  function addPersonalMemory(memory: PersonalMemory) {
    personalMemories.value = [memory, ...personalMemories.value]
  }

  function updatePersonalMemory(id: string, updates: Partial<PersonalMemory>) {
    const idx = personalMemories.value.findIndex((m) => m.memory_id === id)
    if (idx >= 0) {
      personalMemories.value[idx] = { ...personalMemories.value[idx], ...updates }
    }
  }

  function archivePersonalMemory(id: string) {
    personalMemories.value = personalMemories.value.filter((m) => m.memory_id !== id)
  }

  function setEpisodes(list: EpisodicMemory[]) {
    episodes.value = list
  }

  function addEpisode(episode: EpisodicMemory) {
    episodes.value = [episode, ...episodes.value]
  }

  function triggerRefresh() {
    refreshToken.value++
  }

  function reset() {
    personalMemories.value = []
    episodes.value = []
    refreshToken.value = 0
  }

  return {
    personalMemories,
    episodes,
    refreshToken,
    setPersonalMemories,
    addPersonalMemory,
    updatePersonalMemory,
    archivePersonalMemory,
    setEpisodes,
    addEpisode,
    triggerRefresh,
    reset,
  }
})
