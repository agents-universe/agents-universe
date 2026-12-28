// ── Auth ──────────────────────────────────────────────────────────────────────

export interface User {
  userId: string
  displayName: string
}

// ── Project ───────────────────────────────────────────────────────────────────

export interface Project {
  project_id: string
  slug: string
  display_name: string
  parent_id: string | null
  fs_path: string | null
  can_delete: boolean
  category: string
  category_label?: string
  /** Non-canonical locale variants of category_label (label stays zh). */
  category_i18n?: ProjectCategory['i18n']
  created_by: string | null
  /** Creator's display name from the server's Redis cache; null → show created_by. */
  created_by_name?: string | null
  visibility: 'public' | 'private'
  is_owner: boolean
  can_manage: boolean
}

export interface ProjectMember {
  user_id: string
  added_by: string | null
  created_at: string | null
}

/** Per-locale overrides of a canonical value; resolve with utils/localize. */
export type LocaleKey = 'zh-CN' | 'en-US'
export type LocaleOverrides<T> = Partial<Record<LocaleKey, T>>

export interface ProjectCategory {
  slug: string
  label: string
  description: string
  template_count: number
  /** Non-canonical locale variants of label/description (label/description stay zh). */
  i18n?: {
    label?: LocaleOverrides<string>
    description?: LocaleOverrides<string>
  } | null
}

// ── Agent ─────────────────────────────────────────────────────────────────────

export interface EquippedItem {
  slug: string
  description: string
  /** Public skills are on every agent by default and cannot be removed. */
  public?: boolean
  /** Non-canonical locale variants of description (description stays canonical). */
  i18n?: LocaleOverrides<string> | null
}

/** OpenAI reasoning_effort members; no "max" in the OpenAI API. */
export type ReasoningEffort = 'minimal' | 'low' | 'medium' | 'high'

export interface ModelConfig {
  config_id: string
  provider: string
  model_id: string
  key_hint: string | null
  base_url: string | null
  url_mode: 'base_url' | 'full_url'
  /** Auto-route tier; null = not part of auto routing until the user assigns one. */
  complexity_tier: 'low' | 'mid' | 'high' | null
  /** Stored context-window override (tokens); null = use the name-matched default. */
  context_window: number | null
  /** Name-matched window the runtime uses when context_window is null. */
  default_context_window: number | null
  /** Thinking override; null = follow env default (AGENT_EXTENDED_THINKING). */
  thinking_enabled: boolean | null
  /** OpenAI reasoning_effort; null = not sent (reasoning models only). */
  reasoning_effort: ReasoningEffort | null
  is_system: boolean
}

export interface AgentInfo {
  agent_id: string
  slug: string
  label: string
  description: string
  category: string
  /** Non-null when this agent is scoped to a single project. */
  project_id?: string | null
  skills: EquippedItem[]
  workflows: EquippedItem[]
  /** Tool names declared in the agent frontmatter (includes mcp / mcp:<slug> markers). */
  tools?: string[]
  /** Composer placeholder for a fresh conversation (agent-authored, rendered raw). */
  placeholder?: string | null
  /** Example prompts shown as clickable chips on the fresh-conversation card. */
  starter_prompts?: string[]
  /** Non-canonical locale variants of the UI fields above (they stay zh canonical). */
  i18n?: {
    display_name?: LocaleOverrides<string>
    description?: LocaleOverrides<string>
    placeholder?: LocaleOverrides<string>
    starter_prompts?: LocaleOverrides<string[]>
  } | null
}

// ── Conversation ──────────────────────────────────────────────────────────────

export interface Annotation {
  type: 'box' | 'circle' | 'label' | 'arrow'
  x: number
  y: number
  w?: number
  h?: number
  label?: string
  color?: string
}

export interface ImageRecord {
  id: string
  url: string
  alt: string
  width?: number
  height?: number
  annotations?: Annotation[]
}

export interface AttachmentRecord {
  id: string
  url: string
  name: string
  media_type: string
  size: number
  width?: number
  height?: number
}

export interface ToolCallRecord {
  callId: string
  tool: string
  input: Record<string, unknown>
  output?: Record<string, unknown>
  status: 'preparing' | 'running' | 'done' | 'error' | 'interrupted'
  taskId?: string
  currentStep?: string
  nextStep?: string
}

/** Turn lifecycle phases pushed by the server's `turn_status` event. */
export type TurnPhase =
  | 'waiting_model'
  | 'thinking'
  | 'responding'
  | 'running_tool'
  | 'compressing'
  | 'degrading'

export interface Message {
  id: string
  role: 'user' | 'assistant' | 'tool'
  content: string
  /** Persisted reasoning trace (thinking/reasoning) for this message —
   *  rendered as a collapsible block, never as markdown. */
  thinking?: string
  /** Slug of the agent that produced this message (differs from the
   *  conversation default on @-mention turns). */
  agentSlug?: string
  toolCalls?: ToolCallRecord[]
  images?: ImageRecord[]
  attachments?: AttachmentRecord[]
  knowledgeLoaded?: string[]
  modelTier?: string
  modelName?: string
  isError?: boolean
  /** Server-driven actionable hint rendered as a button in this bubble. */
  action?: 'open_context_settings'
  /** Model config the action opens settings for (context-size target). */
  actionConfigId?: string
  /** Partial assistant output cut short by an in-flight user injection. */
  interrupted?: boolean
  /** This turn's own token cost; absent on legacy rows and on
   *  injection-frozen partials (the turn's final message carries it). */
  tokenCount?: number
  timestamp: number
}

export interface SelectionPrompt {
  promptId: string
  fieldKey: string
  question: string
  options: Array<{ label: string; value: string; description?: string }>
  allowOther?: boolean
  kind?: 'selection' | 'text'
  title?: string
  message?: string
  secret?: boolean
  taskId?: string
  serviceKey?: string
  environment?: string
  saveToProjectSecrets?: boolean
  saveToUserTokens?: boolean
}

export interface AgentTask {
  id: string
  title: string
  status: 'pending' | 'running' | 'completed' | 'failed' | 'skipped'
  modelTier?: string
  /** Model that actually executed this subtask (task_started event). */
  modelName?: string
  summary?: string
  error?: string
  currentStep?: string
  nextStep?: string
  progressCompleted?: number
  progressTotal?: number
  dependsOn?: string[]
}

export interface ContextUsage {
  staticFiles: number
  dynamicFiles: number
  deferredFiles: number
  overflowFiles: number
  conversationHistoryTokens: number
  pendingTaskTokens: number
  totalBudget: number
}

export interface DbMessage {
  message_id: string
  role: string
  content: string
  /** Persisted reasoning trace; null on legacy rows / providers that did not
   *  emit thinking. */
  thinking?: string | null
  /** Agent that produced (assistant) / was addressed by (user) this message;
   *  set on @-mention turns that ran a different agent. */
  agent_slug?: string | null
  /** Model that actually produced this reply (auto routing resolves one per
   *  turn; null on legacy rows written before the column existed). */
  model_name?: string | null
  tool_calls: Array<{
    call_id: string
    tool: string
    input: Record<string, unknown>
    output?: Record<string, unknown>
    status: string
    task_id?: string | null
  }>
  images?: ImageRecord[] | null
  attachments?: AttachmentRecord[] | null
  interrupted?: boolean
  /** Turn-level LLM failure (provider exception / empty output); the content
   *  holds the error text when nothing else streamed. */
  error?: boolean
  /** This turn's own token cost; null on legacy rows / frozen partials. */
  token_count?: number | null
  created_at: string
}

export interface CompressResult {
  summary: string
  deleted_count: number
  kept_count: number
  messages: DbMessage[]
}

export interface DbTask {
  task_id: string
  title: string
  status: string
  estimated_complexity?: string
  result_summary?: string
  error_message?: string
  current_step?: string | null
  next_step?: string | null
  progress_completed?: number | null
  progress_total?: number | null
  depends_on?: string[]
}

// ── Knowledge ─────────────────────────────────────────────────────────────────

export interface KnowledgeItem {
  knowledge_id: string
  slug: string
  title: string
  category: string
  completeness_score: number
  tags: string[]
  word_count: number
  /** 'index' is a deprecated alias for 'root' (legacy rows only). */
  knowledge_level: 'root' | 'detail' | 'auto' | 'index'
  parent_slug: string | null
  children_slugs: string[]
  summary: string
  depth: number
  /** Optional: absent on older mocks/fixtures. True = global framework knowledge (read-only). */
  is_global?: boolean
}

export interface KnowledgeChildItem {
  slug: string
  title: string
  summary: string
  has_children: boolean
  depth: number
}

export interface KnowledgeAncestor {
  slug: string
  title: string
}

export interface DynamicLoadedItem {
  slug: string
  boundToTask: string | null
}

// ── Memory ────────────────────────────────────────────────────────────────────

export interface PersonalMemory {
  memory_id: string
  content: string
  tags: string[]
  created_by: string
  created_at: string | null
  updated_at: string | null
  project_id: string | null
}

export interface EpisodicMemory {
  episode_id: string
  conversation_id: string
  summary: string
  key_findings: string[]
  open_questions: string[]
  generated_by: string | null
  created_at: string | null
}

// ── WebSocket ─────────────────────────────────────────────────────────────────

export type WsStatus = 'connecting' | 'connected' | 'disconnected' | 'failed'

export interface WsMessage {
  type: string
  [key: string]: unknown
}

// ── Conversation list ─────────────────────────────────────────────────────────

export interface ConversationItem {
  conversation_id: string
  title: string | null
  agent_id: string | null
  agent_slug: string | null
  token_budget: number
  tokens_used: number
  /** Last turn's context occupancy / model window (nullable until first run). */
  context_tokens?: number | null
  context_window?: number | null
  message_count: number
  active_task_count: number
  total_task_count: number
  is_running?: boolean
  last_run_status?: ConversationRunStatus | null
  created_at: string
  updated_at?: string | null
  has_running_tasks?: boolean
}

// ── Conversation runs (durable per-turn status) ───────────────────────────────

export type ConversationRunStatus = 'running' | 'completed' | 'failed' | 'interrupted'

export interface ConversationRun {
  run_id: string
  status: ConversationRunStatus
  user_message_id: string | null
  started_at: string
  ended_at: string | null
  error_message: string | null
  streaming_snapshot: string | null
  tokens_used: number | null
}

// ── Conversation continuations (/loop, /goal) ─────────────────────────────────

export type ContinuationKind = 'loop' | 'goal'
export type ContinuationStatus = 'active' | 'stopped' | 'completed' | 'failed'

/** Row shape of GET /conversations/{id}/continuation and the loop_status /
 *  goal_status WS frames (the frame additionally carries `type`; `started`
 *  is true only on the start frame that should echo into the chat). */
export interface ContinuationState {
  kind: ContinuationKind
  status: ContinuationStatus
  prompt: string
  interval_seconds: number | null
  max_iterations: number
  iterations_done: number
  last_run_at: string | null
  next_run_at: string | null
  /** True only on the /loop|/goal start frame — drives the chat echo. */
  started?: boolean
}

/** Ephemeral chat line confirming a loop/goal start or terminal state.
 *  Client-only (never persisted) — the panel/status bar stay authoritative
 *  across reloads. */
export interface ContinuationNotice {
  id: string
  kind: ContinuationKind
  action: 'started' | 'stopped' | 'completed' | 'failed'
  text: string
}

// ── Running-turn counts (sidebar badges) ─────────────────────────────────────

/** Absent key = 0. Keys present only when count ≥ 1. */
export interface RunningCounts {
  by_project: Record<string, number>
  by_agent: Record<string, number>
}

// ── Project Secrets ──────────────────────────────────────────────────────────

export interface ProjectSecret {
  secret_id: string
  service_key: string
  environment: string | null
  secret_name: string
  display_name: string | null
  key_hint: string | null
  created_by: string
  updated_at: string | null
}

// ── User Key Vault ────────────────────────────────────────────────────────────

export interface UserTokenEntry {
  service_key: string
  display_name: string | null
  key_hint: string | null
  base_url: string | null
  model_id: string | null
}
