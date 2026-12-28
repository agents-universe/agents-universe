"""schedule_loop_next: conditional injection + loop_pace emission.

The tool exists only while an auto-paced loop iteration runs (the API sets
``active_loop_context`` iff an active loop has ``interval_seconds IS NULL``);
executing it emits ``loop_pace`` so the engine stamps next_run_at.
"""
from __future__ import annotations

from typing import Any

from agent_core.agent import Agent, AgentConfig
from agent_core.skills.registry import SkillRegistry
from agent_core.tools.base import ToolContext
from agent_core.tools.schedule_loop_next import ScheduleLoopNextTool

LOOP_CTX = (
    "## Active Loop (self-paced)\n"
    "Call `schedule_loop_next` before ending the turn."
)


def _make_agent(**kwargs: Any) -> Agent:
    config = AgentConfig(
        slug="loop-tester",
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


def test_tool_injected_only_for_self_paced_loop():
    assert "schedule_loop_next" not in _make_agent()._tools
    # Goal context alone must not bring the pacing tool along.
    assert "schedule_loop_next" not in _make_agent(
        active_goal_context="## Active Goal\nx"
    )._tools

    looped = _make_agent(active_loop_context=LOOP_CTX)
    assert "schedule_loop_next" in looped._tools
    assert looped._tool_ctx.get_tool("schedule_loop_next") is not None


def test_loop_context_renders_in_system_prompt():
    prompt = _make_agent(active_loop_context=LOOP_CTX)._build_system_prompt()
    assert "## Active Loop (self-paced)" in prompt
    assert "## Active Loop" not in _make_agent()._build_system_prompt()


def test_definition_reaches_tool_defs():
    agent = _make_agent(active_loop_context=LOOP_CTX)
    names = [tool.to_definition().name for tool in agent._tools.values()]
    assert "schedule_loop_next" in names


class _RecordingSession:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    async def emit(self, event_type: str, **data: Any) -> None:
        self.events.append((event_type, data))


def _ctx(session: Any = None) -> ToolContext:
    return ToolContext(
        project_id="p1",
        project_fs_path="C:/projects/p1",
        conversation_id="c1",
        user_id="u1",
        session=session,
    )


async def test_execute_emits_loop_pace():
    session = _RecordingSession()
    result = await ScheduleLoopNextTool().execute(
        {"delay_seconds": 300, "reason": "deploy takes ~4m"}, _ctx(session)
    )
    assert result == {
        "scheduled": True,
        "delay_seconds": 300,
        "reason": "deploy takes ~4m",
    }
    assert session.events == [
        ("loop_pace", {"delay_seconds": 300, "reason": "deploy takes ~4m"})
    ]


async def test_execute_clamps_delay():
    session = _RecordingSession()
    tool = ScheduleLoopNextTool()

    big = await tool.execute({"delay_seconds": 999_999}, _ctx(session))
    assert big["delay_seconds"] == 86400
    small = await tool.execute({"delay_seconds": -5}, _ctx(session))
    assert small["delay_seconds"] == 1

    delays = [e[1]["delay_seconds"] for e in session.events]
    assert delays == [86400, 1]


async def test_execute_rejects_non_integer_delay():
    session = _RecordingSession()
    tool = ScheduleLoopNextTool()
    for bad in ("soon", None, True, 3.7):
        result = await tool.execute({"delay_seconds": bad}, _ctx(session))
        assert "error" in result, bad
    assert session.events == []


async def test_execute_without_session_still_schedules():
    result = await ScheduleLoopNextTool().execute({"delay_seconds": 60}, _ctx())
    assert result["scheduled"] is True
