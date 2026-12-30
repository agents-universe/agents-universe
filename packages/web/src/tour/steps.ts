/**
 * Tour step registry — the declarative definition of the guided tours.
 *
 * Two tours share the engine: `main` (first-run onboarding, persisted via
 * `onboarding_completed`) ends in the chat when the user already has a
 * project, or on the create-project dialog when they don't; `knowledge` is a
 * short unpersisted tour fired after every project creation.
 *
 * Steps are evaluated in order; every step's `condition` is re-evaluated at
 * advance time (not tour start), so "does the user have a project" stays
 * fresh. A step whose `waitFor` times out is skipped with a console warning
 * — the tour never blocks on a missing element.
 */
import type { Router } from 'vue-router'
import { useProjectStore } from '@/stores/project'
import type { AppLocale } from '@/i18n'
import { waitForSelector } from './engine'

const MOBILE_BREAKPOINT = 1024 // must match AppLayout.vue

const CHAT_ROUTE = '/projects/{projectId}/chat'

export interface TourActionContext {
  router: Router
  projectId: string | null
}

export interface TourConditionContext {
  /** Id of the step the tour was showing before this one (null at tour start). */
  prevStepId: string | null
}

export interface TourStepChoice {
  /** Rendered as-is (native language names — deliberately not translated). */
  label: string
  value: AppLocale
}

export interface TourStep {
  id: string
  titleKey: string
  bodyKey: string
  /** CSS selector of the highlighted element; omitted for centered steps. */
  target?: string
  placement?: 'top' | 'bottom' | 'left' | 'right'
  /** Route to navigate to before showing this step ('{projectId}' placeholder). */
  route?: string
  /** Side effect before highlighting (open dialog, click a panel tab…). */
  action?: (ctx: TourActionContext) => void | Promise<void>
  /** Selector polled before showing; timeout → step skipped. */
  waitFor?: string
  /** Evaluated at advance time; false → step skipped. */
  condition?: (ctx: TourConditionContext) => boolean
  /** Skip eagerly at ≤1024px (right-panel steps anchor inside overlays there). */
  skipOnMobile?: boolean
  /** No target — dimmed backdrop + centered card (welcome/done). */
  center?: boolean
  /** Interactive choice buttons rendered between body and footer actions. */
  choices?: TourStepChoice[]
}

export function isMobile(): boolean {
  return window.innerWidth <= MOBILE_BREAKPOINT
}

/** Project id used to resolve '{projectId}' route templates. */
export function currentProjectId(): string | null {
  const store = useProjectStore()
  return store.currentProject?.project_id ?? store.projects[0]?.project_id ?? null
}

/** Expand the right panel and activate the tab with the given data-tour-target. */
function clickRightPanelTab(tabId: 'conversations' | 'knowledge' | 'memory') {
  const panel = document.querySelector('.panel-right')
  if (!panel) return
  if (panel.classList.contains('collapsed')) {
    const toggle = panel.querySelector<HTMLElement>('.sidebar-toggle')
    toggle?.click()
  }
  const tab = document.querySelector<HTMLElement>(`[data-tour-target="panel-tab-${tabId}"]`)
  tab?.click()
}

async function openCreateProjectDialog() {
  // The final main step arrives from /settings/tokens, which remounts the
  // layout — the CTA may render a tick after waitForRoute resolved.
  const el = await waitForSelector('.empty-project-btn', 3000)
  if (el instanceof HTMLElement) el.click()
}

function clickIntegrationsTab() {
  document.querySelector<HTMLElement>('[data-tour-target="token-tab-integrations"]')?.click()
}

const noProjects = () => useProjectStore().projects.length === 0
const hasProject = () => currentProjectId() != null

export const MAIN_TOUR_STEPS: TourStep[] = [
  // First, an explicit language pick — the rest of the tour (and the app)
  // renders in the chosen language immediately after the click.
  {
    id: 'language',
    titleKey: 'tour.language.title',
    bodyKey: 'tour.language.body',
    center: true,
    choices: [
      { label: '中文', value: 'zh-CN' },
      { label: 'English', value: 'en-US' },
    ],
  },

  { id: 'welcome', titleKey: 'tour.welcome.title', bodyKey: 'tour.welcome.body', center: true },

  // Create-first-project branch (only when the user has no projects yet)
  {
    id: 'project-cta',
    titleKey: 'tour.projectCta.title',
    bodyKey: 'tour.projectCta.body',
    target: '.empty-project-btn',
    condition: noProjects,
  },
  {
    id: 'create-project-form',
    titleKey: 'tour.createProjectForm.title',
    bodyKey: 'tour.createProjectForm.body',
    target: '.modal-dialog',
    action: openCreateProjectDialog,
    waitFor: '.modal-dialog',
    condition: noProjects,
  },
  {
    id: 'project-created',
    titleKey: 'tour.projectCreated.title',
    bodyKey: 'tour.projectCreated.body',
    center: true,
    waitFor: '.agent-capabilities-card',
    // Only shown right after the create-project form (which the has-project
    // flow never reaches); skipped if the dialog was dismissed without
    // creating anything.
    condition: ({ prevStepId }) => prevStepId === 'create-project-form' && hasProject(),
  },

  // Chat surface (needs a project; steps auto-skip without one)
  {
    id: 'chat-composer',
    titleKey: 'tour.chatComposer.title',
    bodyKey: 'tour.chatComposer.body',
    route: CHAT_ROUTE,
    target: '.composer',
    condition: hasProject,
  },
  {
    id: 'chat-providers',
    titleKey: 'tour.chatProviders.title',
    bodyKey: 'tour.chatProviders.body',
    target: '.composer-providers',
    condition: hasProject,
  },
  {
    id: 'chat-mentions',
    titleKey: 'tour.chatMentions.title',
    bodyKey: 'tour.chatMentions.body',
    target: '.composer-editor',
    condition: hasProject,
  },
  {
    id: 'chat-attach',
    titleKey: 'tour.chatAttach.title',
    bodyKey: 'tour.chatAttach.body',
    target: '.composer-attach',
    condition: hasProject,
  },
  {
    id: 'chat-send',
    titleKey: 'tour.chatSend.title',
    bodyKey: 'tour.chatSend.body',
    target: '.submit-btn',
    condition: hasProject,
  },
  {
    id: 'chat-messages',
    titleKey: 'tour.chatMessages.title',
    bodyKey: 'tour.chatMessages.body',
    target: '.messages-list',
    condition: hasProject,
  },
  {
    id: 'agent-switcher',
    titleKey: 'tour.agentSwitcher.title',
    bodyKey: 'tour.agentSwitcher.body',
    target: '.agent-switcher',
    condition: hasProject,
  },

  // Right panel — three tabs + the always-on context meter (desktop only)
  {
    id: 'right-conversations',
    titleKey: 'tour.rightConversations.title',
    bodyKey: 'tour.rightConversations.body',
    target: '.conv-tree',
    action: () => clickRightPanelTab('conversations'),
    waitFor: '.conv-tree',
    condition: hasProject,
    skipOnMobile: true,
  },
  {
    id: 'right-knowledge',
    titleKey: 'tour.rightKnowledge.title',
    bodyKey: 'tour.rightKnowledge.body',
    target: '.knowledge-panel',
    action: () => clickRightPanelTab('knowledge'),
    waitFor: '.knowledge-panel',
    condition: hasProject,
    skipOnMobile: true,
  },
  {
    id: 'right-memory',
    titleKey: 'tour.rightMemory.title',
    bodyKey: 'tour.rightMemory.body',
    target: '.memory-panel',
    action: () => clickRightPanelTab('memory'),
    waitFor: '.memory-panel',
    condition: hasProject,
    skipOnMobile: true,
  },
  {
    id: 'context-meter',
    titleKey: 'tour.contextMeter.title',
    bodyKey: 'tour.contextMeter.body',
    target: '.context-meter',
    action: () => clickRightPanelTab('conversations'),
    waitFor: '.context-meter',
    condition: hasProject,
    skipOnMobile: true,
  },

  // Full pages
  {
    id: 'top-nav',
    titleKey: 'tour.topNav.title',
    bodyKey: 'tour.topNav.body',
    route: CHAT_ROUTE,
    target: '.center-topnav',
    condition: hasProject,
  },
  {
    id: 'workspace',
    titleKey: 'tour.workspace.title',
    bodyKey: 'tour.workspace.body',
    route: '/projects/{projectId}/workspace',
    target: '.workspace-page',
    condition: hasProject,
  },

  // Settings page lives outside the AppLayout shell — keep it last
  {
    id: 'settings-models',
    titleKey: 'tour.settingsModels.title',
    bodyKey: 'tour.settingsModels.body',
    route: '/settings/tokens',
    target: '.token-config-modal',
    waitFor: '.token-config-modal',
  },
  {
    id: 'settings-integrations',
    titleKey: 'tour.settingsIntegrations.title',
    bodyKey: 'tour.settingsIntegrations.body',
    target: '.token-tabs',
    action: clickIntegrationsTab,
    waitFor: '.token-tabs',
  },

  // The ending splits on whether the user has a project: with one, finish
  // directly in the chat (no create-project prompt — they already picked);
  // without one, land on the create-project dialog as the call to action.
  {
    id: 'finish-in-chat',
    titleKey: 'tour.finishInChat.title',
    bodyKey: 'tour.finishInChat.body',
    route: CHAT_ROUTE,
    condition: hasProject,
    center: true,
  },
  {
    id: 'create-project-prompt',
    titleKey: 'tour.createProjectPrompt.title',
    bodyKey: 'tour.createProjectPrompt.body',
    route: '/app',
    target: '.create-project-dialog',
    action: openCreateProjectDialog,
    waitFor: '.create-project-dialog',
    condition: noProjects,
  },
]

/**
 * Post-creation tour — fired once after every project creation (never
 * persisted). Deliberately short: it interrupts a user who just did real
 * work. Two steps only; on mobile all steps skip and the tour finishes
 * without writing any preference.
 */
export const KNOWLEDGE_TOUR_STEPS: TourStep[] = [
  {
    id: 'knowledge-intro',
    titleKey: 'tour.knowledgeIntro.title',
    bodyKey: 'tour.knowledgeIntro.body',
    route: CHAT_ROUTE,
    target: '.knowledge-panel',
    action: () => clickRightPanelTab('knowledge'),
    waitFor: '.knowledge-panel',
    condition: hasProject,
    skipOnMobile: true,
  },
  {
    id: 'knowledge-copy-template',
    titleKey: 'tour.knowledgeCopyTemplate.title',
    bodyKey: 'tour.knowledgeCopyTemplate.body',
    target: '.knowledge-copy-template-btn',
    condition: hasProject,
    skipOnMobile: true,
  },
]

export type TourId = 'main' | 'knowledge'

export const TOURS: Record<TourId, TourStep[]> = {
  main: MAIN_TOUR_STEPS,
  knowledge: KNOWLEDGE_TOUR_STEPS,
}
