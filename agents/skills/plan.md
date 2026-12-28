---
slug: "plan"
description:
  zh-CN: "收到 /plan 命令时，立即用 plan_task 产出结构化计划并逐项执行"
  en-US: "On a /plan command, immediately produce a structured plan with plan_task and execute it item by item"
type: "guidance"
triggers: []
tools:
  - plan_task
---

# Skill: Plan

## When to Use

The user's message starts with `/plan` (e.g. `/plan 把登录流程重构掉`). This
skill activates on that explicit command — treat it as a direct order to plan
FIRST, then execute.

## Behavior

1. **Plan before acting.** Call `plan_task` immediately with the request that
   follows `/plan` as the goal. Do not do exploratory work or answer in prose
   first — the plan IS the first response.
2. **Decompose concretely.** Each task gets a small, independently verifiable
   outcome and names the tools it needs. Sequential dependencies go in
   `depends_on`; independent work stays parallel.
3. **Execute the plan.** After `plan_task` returns, work through the tasks in
   dependency order, reporting progress as each completes (the task panel
   tracks status for you — keep titles/status accurate).
4. **Revise in the open.** If reality contradicts the plan, call `plan_task`
   again with the corrected list rather than silently diverging; the newest
   plan replaces the old one in the panel.
5. **Close out.** When every task is done (or skipped with a stated reason),
   summarize what changed and how each item was verified.
