Scheduled background tasks (running plus queued) are capped at 64 per process. Scheduled fires over capacity are persisted as `skipped`; manual launches return busy without creating a pending row. Per-schedule launch locks are removed after their final waiter exits.

# Agents Universe — Enterprise AI Agent Framework

## Project Overview

Full-stack enterprise AI agent framework running in Linux containers: autonomous planning, multi-LLM providers (Anthropic / OpenAI / Azure OpenAI / Google Gemini), on-demand knowledge loading, Codex-style web UI.

**Core principle:** project knowledge loads in full on project selection. No embedding model — context via MD cross-references (`[[slug]]`).

## Monorepo Layout

- `packages/agent-core/` — Python 3.12 LLM orchestration engine (pure library, no HTTP)
- `packages/api/` — Python 3.12 FastAPI web service: auth, DB, WebSocket
- `packages/web/` — TypeScript + Vue 3 Codex-style browser UI
- `agents/` — agent definitions (`*.agent.md`) and skills (`skills/**/*.md`)
- `knowledge/` — global framework knowledge base (system/, technical/, _template/); `categories.yaml` — project category registry (template subsets per category)
- `workflows/` — workflow definitions (`*.workflow.md`); agent reads and follows

## Development Commands

```bash
# API (from packages/api/)
PYTHONPATH=src python -m uvicorn api.main:app --port 8000

# Frontend (from packages/web/)
npm run dev

# Knowledge indexer (global tier / one project's workspace)
python -m agent_core.knowledge.index --global-dir ./knowledge
python -m agent_core.knowledge.index --project-dir <project_root> --project-id <uuid>

# DB migrations (from packages/api/)
alembic upgrade head
alembic revision --autogenerate -m "description"

# Docker local stack (fresh clone first: cp docker-compose.example.yml docker-compose.yml)
docker compose up
docker compose up --build
```

## Key Conventions

1. **Token security** — Encrypted tokens are never logged, printed, or included in error messages. AES-256-GCM in `token_vault.py`.
2. **Knowledge cross-links** — `[[slug]]` inside Markdown files; resolved to `knowledge_id` at index time.
3. **Project context loading** — `knowledge/loader.py` two-tier model on project selection: primary files load in full from disk; `knowledge_level: detail` files are indexed in DB (metadata + summary only) and loaded on demand via `knowledge_rw`. `knowledge_role: log` files (`system/history`) load into neither tier — not even the deferred listing; read on demand only.
4. **DB primary keys** — Model layer always client-side `String(36)` + `uuid4()` (`models/_compat.py::new_uuid`), portable across all dialects. Never `IDENTITY`; `UNIQUEIDENTIFIER DEFAULT NEWID()` appears only in MSSQL-only migration DDL branches.
5. **DB drivers** — Four first-class dialects, switched via `DATABASE_URL` (async app driver → sync alembic driver): SQL Server `mssql+aioodbc` → `mssql+pyodbc` (never `pymssql`), PostgreSQL `postgresql+asyncpg` → `postgresql+psycopg2`, MySQL `mysql+aiomysql` → `mysql+pymysql`, SQLite `sqlite+aiosqlite` → `sqlite`. DB_* fields build the default MSSQL URL; `MSSQL_CONNECTION_STRING` is legacy fallback. T-SQL-only DDL must be guarded by dialect branches; SQLite table rewrites use `op.batch_alter_table`; data backfills guard `context.is_offline_mode()`.
6. **Project isolation** — Knowledge queries always scope to `project_id = :current OR project_id IS NULL`. No cross-project queries.
7. **Agent definitions** — Markdown frontmatter + body in `agents/*.agent.md` (global, synced at startup). **Project-scoped agents** live in `{PROJECTS_ROOT}/{slug}/agents/{project_slug}--{name}.agent.md` with matching `skills/` and `workflows/` dirs; lazily synced to the `agents` table (column `project_id`), selectable only within their project, shadowing global skills/workflows of the same slug at runtime. Created/deleted via the 智能体定制专家 conversation (file write/delete + lazy sync) — no restart needed. Models are NOT defined per-agent: configured in Settings → AI Models (`user_model_configs` table), one per conversation. `model_low/mid/high` on the `agents` table and `complexity.py` are legacy — no complexity-based routing at runtime. **@-mention agent routing**: typing `@` in the composer lists agents only (popup-driven; hand-typed `@name` stays plain text); selecting one inserts `@{display_name}` and routes that single turn to the mentioned agent (per-message `agent_id` is a slug, resolved per turn in `handlers.py`). The conversation's default agent is unchanged. Attribution is stored on `messages.agent_slug`; `_load_history` prefixes other agents' replies with `[display_name]:` so the mentioned agent can tell whose output is whose. Mid-run injections cannot switch agents (the running agent owns the turn).
8. **Skill types** — `guidance` (LLM instructions), `template` (code templates), `executable` (runnable code blocks), `composite` (chains other skills).
9. **Workflow definitions** — Same format as skills; files end in `.workflow.md`. No YAML engine — agent reads and executes. `public: true` frontmatter (shared with skills) injects the skill/workflow into every agent's list regardless of its frontmatter, deduped by slug.
10. **Image outputs** — Stored in `{PROJECTS_ROOT}/{slug}/.tmp/media/{conversation_id}/`; served via `/api/media/` with JWT auth. Never stored as DB blobs.
11. **Secret management** - Two-tier encrypted storage: `user_tokens` (per-user, cross-project), `project_secrets` (per-project); both AES-256-GCM in `token_vault.py`. `secret_vault` manages the user vault (list/save/delete); `api_request` resolves secrets via `secret_ref`/`secret_refs` + `secret_scope` (project->user fallback). Secret prompts (`user_confirm` / `api_request`) use `save_to_project_secrets` or `save_to_user_tokens` (mutually exclusive) - plaintext never reaches the LLM. Secrets never stored in `personal_memories` (`memory_rw` rejects them). Keys never put in URL query parameters. Scripts may declare `service_key`s (`automation_scripts.secrets_json`): at run time they resolve from the trigger identity's vault with the same project→user fallback and inject as `AGENT_SECRET_<KEY>` env vars that exist only in the child process env — redacted before log persistence, never written to `ScriptRun` columns.
12. **MCP integration** - Agents connect to external MCP (Model Context Protocol) servers declared in `knowledge/integrations/mcp-servers.md` (project-level YAML catalog). Agent frontmatter `tools:` list declares `mcp` (all enabled servers) or `mcp:<slug>` (specific). Tools discovered at runtime, injected as `mcp__<server>__<tool>` via `attach_mcp_tools()` in `handlers.py` (before `agent.run()`). Transport: Streamable HTTP with SSE fallback. Secrets reuse `project_secrets`/`user_tokens` via `secret_ref`; SSRF validation, header blacklist, destructive-tool confirmation gate, and response redaction are built in. `MCPConnectionManager` holds connections per `ToolContext` (cleaned up in `ToolContext.cleanup()`). MCP failures never block the conversation (degraded to warning).
13. **Scheduled tasks** - Fourth top-level tab (`/projects/:id/schedules`); tables `scheduled_tasks` + `scheduled_task_runs`, three target types: `script` / `playwright` / `agent` (prompt handed to an agent). Cron parsing lives in `agent_core.scheduling.cron` (5-field, POSIX dom/dow OR semantics, `zoneinfo`) — no `croniter` dependency; API and the `scheduler` tool share it. The loop is **in-process asyncio** (`services/scheduler.py`, `SCHEDULER_ENABLED` to disable) and assumes a **single replica** — multiple workers would need a distributed lock. Due occurrences are claimed with a DB compare-and-swap (`UPDATE ... WHERE next_run_at = :observed`, `rowcount != 1` → skip), **missed runs are skipped, never replayed**, and a startup sweep settles leftover `pending`/`running` rows as `failed`. Script / Playwright targets reuse `script_runs` and `/ws/script-runs/{run_id}` (with `triggered_by` = task creator); agent targets call `run_turn(interactive=False)` under `manager.claim_turn` — losing the claim records `skipped` rather than interrupting a user turn. Results are delivered with `_persist_assistant_message` plus a `conversation_updated` WS event. Tasks store no credentials; prompts are plaintext in the DB and must never contain secrets. Script runs execute under `ScriptRun.triggered_by` = the trigger identity (scheduled → `ScheduledTask.created_by`, manual → the clicking user); a script's `secrets_json`/`tools_json` declarations resolve and call as that identity — secrets from its vault (see convention 11), tools through the per-run loopback `ToolBridge` with a fail-closed deny list (`SCRIPT_TOOL_DENY`, headless contexts refuse every confirmation gate).
14. **No corporate identifiers** - Neither commit identity nor file content may carry an employer email domain or an intranet hostname. Set `user.email` to a GitHub noreply address, and use reserved `example.com`-family hosts for every sample URL, hostname, test fixture and knowledge-base example. Self-check before committing: `git log -1 --format='%an <%ae> %cn <%ce>'`, plus a scan of the diff for real internal hosts. Enforced automatically by `scripts/check_commit_hygiene.py` — the `commit-identity` / `url-policy` pre-commit hooks and the CI `hygiene` job, driven by `.commit-hygiene.toml` (banned email substrings, allowed URL hosts). A legitimately public domain needs a reviewed entry in that file; a line carrying `hygiene:allow-url` is exempt.
15. **Agent delegation is nested, not a handoff** — an agent that lacks a capability calls `delegate_agent`, which runs another agent **inside the same turn** as a nested `run_turn(..., delegation=...)`: the parent blocks on the tool call, gets a result dict back, and writes the final answer itself. The conversation is never moved to another agent (that is @-mention routing, a separate mechanism). The nested turn's events go through a **fail-closed** `DelegationTransport` whitelist — `stream_delta`, `stream_end`, `abort_ack`, `error`, `task_*`, `token_update` are dropped rather than forwarded, or they would hijack the parent's bubble/panel/counters. **A delegated turn must never touch conversation-level state**: no `claim_turn`, no `register_session`, no draining pending injections, no `drop_uploads`, no `release_turn`, no `conversation_runs` row, no `agent_tasks` sweep — those belong to the top-level turn, and `agent_turn.py` guards each with an explicit `nested` condition. **Delegated turns start with isolated context** (`AGENT_DELEGATION_ISOLATED_CONTEXT`, default on): no conversation history is preloaded — the child gets only its own system prompt, the brief, and its knowledge, and receives a `load_conversation_history` tool (injected, not declarable) to page prior messages on demand; the brief must therefore be self-contained, and `AGENT_DELEGATION_ISOLATED_CONTEXT=false` restores the legacy preloaded-history behavior. Consequences worth knowing: the sub-agent's reply is persisted as its own `messages` row with its own `agent_slug` (the UI's existing attribution badge, and `_load_history` prefixes it `[display_name]:`), while anything the user types *during* the delegation is consumed by the parent at its next step boundary and is invisible to the child. Depth is capped (`AGENT_DELEGATION_MAX_DEPTH`, default 2, `0` disables), a slug already in the chain is refused, and a per-conversation lock serializes concurrent delegations — it must be inherited via `holds_gate` or a grandchild re-enters a lock its ancestor holds. Delegation deliberately widens privilege (a narrow agent borrows a wide one), so the sub-agent's own confirmation gates still apply. An agent whose frontmatter declares `delegate_agent` also gets a compact `## Available Agents` roster injected into its system prompt at turn start (`Agent._build_agents_prompt`, same filesystem source and `delegates_to`/chain filtering as `list_agents`); the injected section is a per-turn snapshot, `list_agents` remains the fresh view.
16. **QQ / 企微群渠道 (group channels)** — two tables: `channel_apps` (per-platform app credentials as one AES-256-GCM JSON blob in `encrypted_credentials`, API returns `key_hint` only) and `channel_bindings` (external group → project, sticky `conversation_id` with no FK). Inbound webhooks (`/api/channels/hooks/{qq|wecom}/{path_secret}`) are **public but triple-gated**: `CHANNELS_ENABLED` kill switch → unguessable `path_secret` capability URL → platform signature (QQ Ed25519 over timestamp+nonce+body; WeCom SHA1 + AES-256-CBC with receiveid check) — verified in `services/channel_crypto.py`, fail-closed. Trigger model is **@-mention only**: non-@ messages persist with a `[sender]` prefix and never spend tokens; mentions run `run_turn(interactive=False)` under `manager.claim_turn` (busy → skip, never queue) + `agent_turn_slot_guard`, with the webhook returning 200 before the LLM runs (background task, platforms retry slow callbacks). Conversations use `conversations.source='channel'` and **stay visible in the sidebar** (only `'publish'` is filtered); `load_conversation_history` is injected for `source='channel'` turns (group transcript can outgrow the 200-message preload). Outbound base URLs are hardcoded (`api.sgroup.qq.com` / `qyapi.weixin.qq.com`) — structurally SSRF-safe; client errors are scrubbed of tokens. Like the scheduler, the pipeline assumes a **single replica** (process-local claims/semaphores). Config lives in Settings → 外部集成 (渠道应用 + 群绑定); knowledge doc: `knowledge/_template/channel-integrations.md`; agent: `agents/group-assistant.agent.md` (orchestrator routing row required).
17. **A2A protocol for published agents** — published agents also speak the Agent2Agent protocol alongside the plain publish SSE API: Agent Card at `GET /api/p/{publish_id}/agent-card.json` (plus `/.well-known/agent-card.json` and `/.well-known/agent.json` aliases; public, but 404 when `api_enabled=false` or the project is private, and carries no key material), JSON-RPC endpoint at `POST /api/p/{publish_id}/a2a` (publish API key via `Authorization: Bearer` / `X-API-Key`, same `_authorize_publish_key` as `/stream`). **Dual dialect** chosen by the request's method name: v1.0 (`SendMessage` / `SendStreamingMessage` / `GetTask` / `ListTasks` / `CancelTask`, `TASK_STATE_*` enums, `{statusUpdate:{}}` wrappers) and 0.3 legacy (`message/send` etc., `kind` discriminators, lowercase states) — responses are rendered in the caller's dialect. An A2A **task** maps to a `conversation_runs` row (`run_id`), a **context** to the publish conversation (`contextId` = `conversation_id`; a client-invented one falls through to the `thread_id` namespace). Gated by `api_enabled` (no separate toggle, no migration); every run reuses the publish runtime (`_publish_semaphore`, `claim_turn`, `ensure_abort_event`, `run_turn(interactive=False)` under the publisher's pinned model) — `services/a2a.py` (shapes/converters) + `routers/a2a.py` (routes/dispatch). Refused with spec codes: `SubscribeToTask` → `-32004`, push-notification methods → `-32003`, unknown → `-32601`; auth failures stay HTTP 401/403, protocol failures are HTTP 200 JSON-RPC error envelopes.
18. **/loop · /plan · /goal conversation commands** — parsed in the WS message branch *before* claim/injection (`services/commands.py`, only `loop`/`goal` prefixes; everything else incl. `/plan` passes through to the LLM). Control actions (`stop`, bare status) never spend tokens; `start` upserts the single active `conversation_continuations` row per conversation (starting one kind stops the other), broadcasts the frame with `started: true` (the client prints the chat echo from it), and spawns the in-process engine (`services/continuation.py`, single-replica like the scheduler) which re-feeds `run_turn(interactive=False)` under `claim_turn` (busy → wait, never interleave) with `max_iterations` caps (loop 20 / goal 50). **Loop pacing**: fixed `interval_seconds` stamps `next_run_at = start + interval` at the bump (sleep-until = pacing from run start); `interval_seconds IS NULL` is *self-paced* — the turn gets an `## Active Loop` block plus the force-injected `schedule_loop_next` tool (emits `loop_pace` → `pace()` stamps `next_run_at`; no call falls back to `AUTO_FALLBACK_SECONDS` = 60). Goal completion is the force-injected `mark_goal_complete` tool (Agent injects it iff `active_goal_context` non-empty; execution emits `goal_status` → `forward_events` flips the row); both context blocks are skipped for nested turns. State reaches clients as `loop_status` / `goal_status` / `loop_pace` WS frames (in `session.py`'s close-drain whitelist) + `GET/POST .../continuation[/stop]`; the 计划 right-panel tab (`PlanPanel.vue`), the composer-adjacent `ContinuationBar.vue`, and ephemeral `ConversationNotice` lines (start/terminal echo, store-driven) render it. `/plan` is the `agents/skills/plan.md` skill (explicit `/slug` match → steer to `plan_task`), visualized by the existing task pipeline. Engines resume for `active` rows at lifespan startup and are stopped on conversation/project deletion.

## Sub-project Workspace Structure

`PROJECTS_ROOT` is a **required** env var pointing to an external directory (outside the repo). Sub-projects created via `POST /api/projects` get an isolated workspace:

```
{PROJECTS_ROOT}/
└── {slug}/
    ├── agents/        ← project-scoped agent definitions (*.agent.md)
    ├── skills/        ← project-scoped skills (shadow global same-slug)
    ├── workflows/     ← project-scoped workflows (shadow global same-slug)
    ├── knowledge/      ← initialized from knowledge/_template/ (subset by category, see knowledge/categories.yaml)
    ├── tests/          ← initialized with Playwright scaffold (scaffold/tests/); QA agent generates test scripts here
    └── .tmp/
        ├── media/{conversation_id}/   ← screenshots and generated images
        └── work/                      ← temporary working files
```

## Architecture Decisions

- **Python for agent-core + API**: Richer AI/ML ecosystem (all LLM SDKs).
- **No embedding model**: knowledge loaded in full per project; no vector search, no sentence-transformers dependency.
- **CodeMirror 6 in Composer**: Multi-line Markdown input with `@mention` and `/command` support.
- **Completeness score denormalized**: stored in `knowledge_metadata` to avoid recomputation on every read.
- **Redis for session + active users**: OAuth session keyed `session:{session_id}` (TTL=24h), active users tracked via sorted set.
- **Agentic Loop**: `plan_task` tool triggers structured task planning; tasks tracked in `agent_tasks` DB table.

## Files Never to Commit

- `.env` — all secrets
- `.claude/settings.local.json`
- Anything under `PROJECTS_ROOT` — sub-project workspaces are user data, not application code

## Testing Strategy

- `agent-core`: pytest + pytest-asyncio; mock LLM providers via recorded VCR cassettes.
- `api`: pytest + httpx AsyncClient; test DB uses SQLite in-memory (SQLAlchemy 2.x is dialect-agnostic for most queries).
- `web`: Vitest + Vue Test Utils.
