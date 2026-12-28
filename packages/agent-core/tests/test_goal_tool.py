"""mark_goal_complete: conditional injection + goal_status emission.

The tool is framework-level behavior for an ACTIVE goal only — Agent forces
it into the registry exactly when ``active_goal_context`` is non-empty
(same contract as plan_task's allowlist exemption), and executing it emits
``goal_status`` on the session for the API side to persist.
"""
from __future__ import annotations

from typing import Any

from agent_core.agent import Agent, AgentConfig
from agent_core.skills.registry import SkillRegistry
from agent_core.tools.base import ToolContext
from agent_core.tools.goal import MarkGoalCompleteTool

GOAL_CTX = (
    "## Active Goal\nmake it green\n\n"
    "You are autonomously advancing toward this goal across turns."
)


def _make_agent(**kwargs: Any) -> Agent:
    config = AgentConfig(
        slug="goal-tester",
        description="test",
        system_prompt="You are a test agent.",
        tools=[],
    )
    tool_context = ToolContext(
        project_id="p1",
        project_fs_path="C:/projects/p1",
        conversation_id="c1",
        user_id="u1",
    )
    return Agent(
        config=config,
        credentials={},
        tier_models={},
        skill_registry=SkillRegistry(),
        tool_context=tool_context,
        **kwargs,
    )


def test_tool_injected_only_with_active_goal():
    without = _make_agent()
    assert "mark_goal_complete" not in without._tools

    with_goal = _make_agent(active_goal_context=GOAL_CTX)
    assert "mark_goal_complete" in with_goal._tools
    # Registered with the tool context like every other tool.
    assert with_goal._tool_ctx.get_tool("mark_goal_complete") is not None
    assert without._tool_ctx.get_tool("mark_goal_complete") is None


def test_goal_context_renders_in_system_prompt():
    agent = _make_agent(active_goal_context=GOAL_CTX)
    prompt = agent._build_system_prompt()
    assert "## Active Goal" in prompt
    assert "make it green" in prompt

    plain = _make_agent()
    assert "## Active Goal" not in plain._build_system_prompt()


def test_goal_tool_definition_reaches_tool_defs():
    agent = _make_agent(active_goal_context=GOAL_CTX)
    names = [tool.to_definition().name for tool in agent._tools.values()]
    assert "mark_goal_complete" in names


class _RecordingSession:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    async def emit(self, event_type: str, **data: Any) -> None:
        self.events.append((event_type, data))


async def test_execute_emits_goal_status_completed():
    tool = MarkGoalCompleteTool()
    ctx = ToolContext(
        project_id="p1",
        project_fs_path="C:/projects/p1",
        conversation_id="c1",
        user_id="u1",
    )
    session = _RecordingSession()
    ctx.session = session  # type: ignore[assignment]

    result = await tool.execute({"summary": "all tests green"}, ctx)

    assert result == {"completed": True, "summary": "all tests green"}
    assert session.events == [
        ("goal_status", {"status": "completed", "summary": "all tests green"})
    ]


async def test_execute_without_session_still_completes():
    tool = MarkGoalCompleteTool()
    ctx = ToolContext(
        project_id="p1",
        project_fs_path="C:/projects/p1",
        conversation_id="c1",
        user_id="u1",
    )
    result = await tool.execute({"summary": "done"}, ctx)
    assert result["completed"] is True
