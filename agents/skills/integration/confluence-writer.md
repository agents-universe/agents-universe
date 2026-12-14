---
slug: "integration/confluence-writer"
type: "guidance"
description:
  zh-CN: "把文档按 Confluence 原生格式发布成页面：正文用 wiki/storage 而非 Markdown，图用实例已装的 PlantUML 宏，写前查重优先更新已有页、写后回读验证"
  en-US: "Publish documents as Confluence pages in native Confluence format: wiki/storage bodies instead of Markdown, diagrams via the instance's installed PlantUML macro, search-before-create preferring updates, and read-back verification after every write"
triggers:
  - "写confluence"
  - "创建 confluence 页面"
  - "更新 confluence 页面"
  - "create confluence page"
  - "update confluence page"
  - "publish to confluence"
tools:
  - confluence
---

# Skill: Confluence Writer

## Trigger Conditions

- The user asks to write, create, update, or publish a Confluence page (e.g. `把设计说明发布到 Confluence`, `create a Confluence page for the test plan`).
- A workflow enters a "document publishing" stage whose target is Confluence.
- A diagram must be drawn **inside** a Confluence page.

## Rule 1 — Never write Markdown into a Confluence body

The `confluence` tool submits `body` verbatim as the chosen representation — there is **no Markdown auto-conversion**:

- Markdown written into the body renders literally: `#` stays `#`, `**` stays `**`, `|---|` stays `|---|`.
- Do **not** transfer habits from two places that DO convert:
  - **Jira** comments/descriptions are auto-converted from Markdown — Confluence gets no such treatment.
  - **In-chat display**: `chart_renderer` (Mermaid) and image markdown render in the conversation UI only. They have zero effect on a Confluence page.

Write Confluence-native syntax (Rule 2–4) instead.

## Rule 2 — Always pass `body_format` explicitly: use `wiki`

- Every `create_page` / `update_page` call **must** pass `body_format` explicitly — the tool's default is `storage`, not wiki.
- **This skill standardizes on `body_format="wiki"`**:
  1. Proven in-repo: `agents/skills/performance/perf-scenario-writeback.md` publishes wiki bodies and reads them back successfully.
  2. Wiki syntax is short and has no XHTML well-formedness risk — one unclosed storage tag → REST 400.
  3. Confluence converts wiki → storage server-side on save; nothing is lost.
- Exception: use `body_format="storage"` only when the target page is already storage-based and you need nesting wiki cannot express. Keep one format for the page's lifetime — never alternate formats across updates of the same page.
- Read-back (`get_pages`) always returns cleaned text regardless of the write format.

## Rule 3 — Wiki markup quick reference

| Element | Wiki markup |
|---|---|
| Heading | `h1. Level 1` / `h2. Level 2` / `h3. Level 3` — **trailing dot + space**; start page structure at h2/h3 |
| Bold / italic | `*bold*` / `_italic_` |
| List | `* item`, `** nested item`; ordered `# step`, `## sub-step` |
| Table | header row `||Col A||Col B||`, data rows `\|a\|b\|` — avoid literal `\|` inside cells |
| Link | `[text\|https://example.com]`, `[text\|Target Page Title]`, `[Target Page Title]` |
| Code block | `{code:python}...{code}`; plain text `{noformat}...{noformat}` |
| Info / warning | `{info}...{info}`, `{warning}...{warning}` — body macros close by **repeating the macro name** |
| Horizontal rule | `----` |

Page skeleton example:

```
h2. Overview
{info}Owner: team-x | Status: draft | Updated: 2026-12-14{info}
h2. Scope
* In scope: ...
* Out of scope: ...
h2. Key Decisions
||Decision||Rationale||Status|
|Adopt wiki format|Native rendering|Accepted|
h2. Flow
{code:python}
validate(input) -> normalize -> persist
{code}
```

## Rule 4 — Storage (XHTML) quick reference — exception path only

When Rule 2's exception applies, the body must be **well-formed XML**:

- Headings `<h2>...</h2>`, emphasis `<strong>`, lists `<ul><li>...</li></ul>`, tables `<table><tbody><tr><th>..</th><td>..</td></tr></tbody></table>`, links `<a href="https://example.com">text</a>`.
- Escape `&` → `&amp;`, `<` → `&lt;`, `>` → `&gt;` in text.
- Macros:
  - info: `<ac:structured-macro ac:name="info"><ac:rich-text-body><p>...</p></ac:rich-text-body></ac:structured-macro>` (warning: same shape, `ac:name="warning"`).
  - code: `<ac:structured-macro ac:name="code"><ac:parameter ac:name="language">python</ac:parameter><ac:plain-text-body><![CDATA[...]]></ac:plain-text-body></ac:structured-macro>`.
- An unclosed tag → REST 400. On 400, fix the markup or switch back to wiki.

## Rule 5 — Diagrams inside pages: PlantUML macro only

The Confluence instance has the **PlantUML macro plugin** installed. Diagrams in page bodies must use it.

**Forbidden in page bodies**: Mermaid code fences, `chart_renderer` PNG links (`![](/api/media/...)`), ASCII art. Those belong to in-chat display only (see Rule 1).

**Wiki form** (this skill's default):

```
{plantuml}
@startuml
Alice -> Bob: request
@enduml
{/plantuml}
```

**Storage form** (when Rule 4's exception applies):

```xml
<ac:structured-macro ac:name="plantuml">
  <ac:plain-text-body><![CDATA[
  @startuml
  Alice -> Bob: request
  @enduml
  ]]></ac:plain-text-body>
</ac:structured-macro>
```

**Macro-syntax verification (required on first use in an environment):** the exact closing form and macro name depend on the installed plugin version. Publish a small draft page first, read it back, and **visually confirm the diagram renders** (ask the user or check the page). If it does not render, try in order:

1. Closing by repeating the macro name: `{plantuml}...{plantuml}` (the standard Atlassian wiki convention).
2. Macro-name casing: `{Plantuml}` / `{PlantUML}` — some plugins register the macro with different casing.
3. Storage variant with `<ac:rich-text-body>` instead of `<ac:plain-text-body>`.

If none renders, report the blocker to the user — do not silently fall back to Mermaid or an image link.

**Diagram selection:**

- Sequence (`@startuml ... @enduml` with actors): interactions and call order between roles/services (login flow, API call chain).
- Activity/flowchart: decision branches and steps (approval flow, release process).
- Class/entity: data models and structure (table relationships, domain objects).

**Language and size:** keep type/field/method identifiers in code (English); descriptive labels follow the page's prose language (`AGENT_DEFAULT_LANGUAGE`). ≤15 lines of source per diagram, ≤3 diagrams per page — split complex logic into multiple diagrams or explain in prose. Diagrams supplement tables; they never replace them.

## Rule 6 — Search before create; update instead of duplicating

1. Before writing, check for an existing page:
   - `confluence(operation="search", cql='type = page AND space = "<SPACE-KEY>" AND title ~ "<keyword>"')`, or
   - `confluence(operation="get_page_tree", root_page_id="<ROOT>")` when a parent is known.
2. Existing page → `update_page` (pass `page_id`, `title`, `body`, `body_format="wiki"`; the tool bumps the version). No match → `create_page`. **Never create a duplicate page for the same topic.**
3. If `space_key` or `parent_page_id` is not specified by the user, ask via `user_confirm` — never guess. The parameter name is `parent_page_id` (not `parent_id`).

## Rule 7 — Read back after every write

1. Immediately after `create_page` / `update_page`: `confluence(operation="get_pages", page_ids=["<RETURNED-ID>"], include_body=true)`.
2. Verify four things:
   - **Content complete** — every section heading, table row/column present.
   - **No literal Markdown residue** — look for `**` or stray `|` pipes and bare `#` mid-sentence. Note: the reader converts real headings to `# text` and list items to `- text`, so those are normal; symbols the converter would never emit (`**`, table pipes) mean the wrong format was written.
   - **No mojibake** — the tool repairs latin1→utf8 automatically; if text is still garbled, stop and report.
   - **Diagram source present** — `@startuml` / `{plantuml}` visible in the read-back body.
3. Mismatch → fix → read back again until clean. **Never report success from the write call's `success` field alone.**
4. Re-runs update in place via `update_page`. **Never delete pages** — history is the audit trail.

## Content Rules

1. No secrets, no real user data, no corporate identifiers — sample URLs use the example.com family.
2. Prose language follows `AGENT_DEFAULT_LANGUAGE`; diagram identifiers stay in code form.
3. When publishing a long local document, compress into sections, matrices, and key statements — do not dump the whole file verbatim (mirrors `confluence-reader`'s compression principle).
4. Evidence pointers are workspace-relative paths; file contents with tokens or raw logs stay out of the page.

## Error Handling

- `storage` 400 → check well-formedness/escaping, or switch to wiki.
- Macro not rendering → the three candidates in Rule 5, in order; then report to the user.
- 403 / space not found → report to the user (permissions or wrong `space_key`); do not retry blindly.
- Page too large (tool caps at 5MB) → split content into child pages.
- Credentials missing / `ATLASSIAN_BASE_URL` unset → point the user at Settings → Integrations; never fabricate a "written" status.

## Related Skills

- Reading Confluence into project knowledge: `agents/skills/integration/confluence-reader.md`.
- Performance scenario writeback (domain-specific Jira/Confluence rules): `agents/skills/performance/perf-scenario-writeback.md`. This skill is the general format authority for Confluence page bodies.
