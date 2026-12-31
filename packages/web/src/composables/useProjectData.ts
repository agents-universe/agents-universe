import { onMounted, watch } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { useProjectStore } from '@/stores/project'
import { useFavoritesStore } from '@/stores/favorites'
import { useTourStore } from '@/stores/tour'
import { projectsApi } from '@/api/projects'

export function useProjectData() {
  const store = useProjectStore()
  const favoritesStore = useFavoritesStore()
  const tourStore = useTourStore()
  const router = useRouter()
  const route = useRoute()

  /** Send /app → the active project's chat when the user already has a
   *  project; /app (create-project page) is only for users with none.
   *  Skipped while a tour runs: the main tour's final step deliberately
   *  routes to /app and opens the create dialog — that flow stays as-is. */
  function redirectAppToChat() {
    if (route.path !== '/app') return
    if (tourStore.isActive) return
    const projects = store.projects
    if (projects.length === 0) return
    const savedId = store.getSavedProjectId()
    const saved = savedId ? projects.find(p => p.project_id === savedId) : null
    const favorited = favoritesStore.resolvedFavoriteProjects
    const target = saved ?? (favorited.length > 0 ? favorited[0] : projects[0])
    store.setCurrentProject(target)
    router.push(`/projects/${target.project_id}/chat`)
  }

  onMounted(async () => {
    if (store.projects.length === 0) {
      try {
        const projects = await projectsApi.getProjects()
        store.setProjects(projects)
      } catch (e) {
        console.error('Failed to load project data', e)
        return
      }
    }

    const projects = store.projects
    if (projects.length === 0) return

    const routeProjectId = route.params.projectId as string | undefined

    if (routeProjectId) {
      const match = projects.find(p => p.project_id === routeProjectId)
      if (match && !store.currentProject) {
        store.setCurrentProject(match)
      }
    } else {
      redirectAppToChat()
    }
  })

  // Vue Router reuses the AppLayout instance across /app ↔ /projects/*, so
  // onMounted does not re-run on a later navigation to /app — watch the path
  // or a user with a project keeps seeing the create-project page.
  watch(() => route.path, redirectAppToChat)
}
