"""/loop and /goal command parsing (services/commands.py)."""
from __future__ import annotations

from api.services.commands import (
    DEFAULT_GOAL_MAX_ITERATIONS,
    DEFAULT_LOOP_MAX_ITERATIONS,
    parse_command,
)


# ── pass-through ──────────────────────────────────────────────────────────────

def test_plain_message_is_not_a_command():
    assert parse_command("hello") is None
    assert parse_command("") is None
    assert parse_command("   ") is None
    assert parse_command(None) is None  # type: ignore[arg-type]


def test_plan_and_unknown_slugs_pass_through():
    """Only loop/goal are commands — /plan and skill /slug stay prompts."""
    assert parse_command("/plan 实现登录重构") is None
    assert parse_command("/analysis/dataviz chart please") is None
    assert parse_command("/looping forever") is None  # head is not 'loop'
    assert parse_command("/goals are great") is None


# ── status & stop ─────────────────────────────────────────────────────────────

def test_bare_commands_are_status_queries():
    assert parse_command("/loop") == _cmd("loop", "status")
    assert parse_command("/goal") == _cmd("goal", "status")
    assert parse_command("  /loop  ") == _cmd("loop", "status")


def test_stop_is_case_insensitive():
    assert parse_command("/loop stop") == _cmd("loop", "stop")
    assert parse_command("/goal STOP") == _cmd("goal", "stop")


# ── loop start ────────────────────────────────────────────────────────────────

def test_loop_interval_units():
    for text, seconds in (
        ("/loop 30s check", 30),
        ("/loop 5m check", 300),
        ("/loop 1h check", 3600),
        ("/loop 45 check", 45),
    ):
        cmd = parse_command(text)
        assert cmd is not None, text
        assert cmd.kind == "loop"
        assert cmd.action == "start"
        assert cmd.interval_seconds == seconds, text
        assert cmd.prompt == "check", text
        assert cmd.max_iterations == DEFAULT_LOOP_MAX_ITERATIONS, text


def test_loop_auto_means_no_interval():
    cmd = parse_command("/loop auto ping")
    assert cmd is not None
    assert cmd.interval_seconds is None
    assert cmd.prompt == "ping"


def test_loop_default_interval_is_auto_and_default_max():
    cmd = parse_command("/loop ping")
    assert cmd is not None
    assert cmd.interval_seconds is None
    assert cmd.max_iterations == DEFAULT_LOOP_MAX_ITERATIONS


def test_loop_max_flag():
    cmd = parse_command("/loop --max 3 ping")
    assert cmd is not None
    assert cmd.max_iterations == 3
    assert cmd.prompt == "ping"
    cmd = parse_command("/loop 5m --max 7 ping")
    assert cmd is not None
    assert cmd.interval_seconds == 300
    assert cmd.max_iterations == 7
    assert cmd.prompt == "ping"


def test_loop_prompt_preserves_inner_spacing():
    cmd = parse_command("/loop 5m  check   deployment status")
    assert cmd is not None
    assert cmd.prompt == "check   deployment status"


def test_loop_malformed_shapes_pass_through():
    assert parse_command("/loop 5m") is None  # no prompt
    assert parse_command("/loop --max") is None
    assert parse_command("/loop --max abc ping") is None


def test_loop_non_interval_first_token_is_prompt():
    # "5x" / "0s" are not valid intervals, so they start the prompt (auto
    # pacing) instead of being rejected or misread as a zero interval.
    for first in ("5x", "0s"):
        cmd = parse_command(f"/loop {first} ping")
        assert cmd is not None, first
        assert cmd.interval_seconds is None, first
        assert cmd.prompt == f"{first} ping", first


# ── goal start ────────────────────────────────────────────────────────────────

def test_goal_start_takes_rest_as_goal():
    cmd = parse_command("/goal 把测试跑绿")
    assert cmd is not None
    assert cmd.kind == "goal"
    assert cmd.action == "start"
    assert cmd.prompt == "把测试跑绿"
    assert cmd.max_iterations == DEFAULT_GOAL_MAX_ITERATIONS
    assert cmd.interval_seconds is None


def test_goal_start_with_max():
    cmd = parse_command("/goal --max 5 ship the release")
    assert cmd is not None
    assert cmd.max_iterations == 5
    assert cmd.prompt == "ship the release"


def test_goal_malformed_passes_through():
    assert parse_command("/goal --max") is None
    assert parse_command("/goal --max x text") is None


def test_goal_with_only_whitespace_is_status():
    assert parse_command("/goal   ") == _cmd("goal", "status")


def _cmd(kind: str, action: str, *, prompt: str = "", interval=None, max_iterations=None):
    from api.services.commands import ParsedCommand

    return ParsedCommand(
        kind=kind,
        action=action,
        prompt=prompt,
        interval_seconds=interval,
        max_iterations=max_iterations,
    )
