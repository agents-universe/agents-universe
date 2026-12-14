"""confluence-writer skill: loads clean, triggers bilingually, carries the format rules.

The rules live in a guidance skill (not code): the `confluence` tool submits
bodies verbatim, so the body must teach wiki/storage (never Markdown), the
PlantUML macro for page diagrams, search-before-create, and read-back
verification.
"""

from __future__ import annotations

import re
from pathlib import Path

from agent_core.skills.loader import load_skill
from agent_core.skills.registry import SkillRegistry
from agent_core.tools.registry import _CORE_TOOLS, _OPTIONAL_TOOL_MODULES

REPO_ROOT = Path(__file__).resolve().parents[3]
SKILL_PATH = REPO_ROOT / "agents" / "skills" / "integration" / "confluence-writer.md"
SLUG = "integration/confluence-writer"

_CJK_RE = re.compile(r"[一-鿿]")


def _skill():
    return load_skill(SKILL_PATH)


def test_slug_matches_path_and_metadata():
    skill = _skill()
    assert skill.slug == SLUG
    assert skill.skill_type == "guidance"
    assert skill.description
    assert skill.description_i18n.get("zh-CN")
    assert skill.description_i18n.get("en-US")


def test_triggers_are_bilingual():
    skill = _skill()
    assert skill.triggers
    assert any(_CJK_RE.search(t) for t in skill.triggers), "missing zh trigger"
    assert any(not _CJK_RE.search(t) for t in skill.triggers), "missing en trigger"


def test_tools_are_valid():
    valid = {tool.name for cls in _CORE_TOOLS for tool in (cls(),)} | set(_OPTIONAL_TOOL_MODULES)
    assert set(_skill().tools) == {"confluence"}
    assert set(_skill().tools) <= valid


def test_write_requests_activate_skill():
    reg = SkillRegistry()
    reg.load_dir(SKILL_PATH.parent.parent)
    expectations = {
        "帮我创建 confluence 页面": SLUG,
        "请更新 confluence 页面的内容": SLUG,
        "create confluence page for the design doc": SLUG,
        "publish to confluence the test report": SLUG,
    }
    for msg, expected in expectations.items():
        slugs = [s.slug for s in reg.matching_triggers(msg)]
        assert expected in slugs, f"{msg!r} did not activate {expected}: {slugs}"


def test_body_carries_format_and_plantuml_rules():
    body = _skill().body
    # Native format: no Markdown, explicit body_format
    assert "Markdown" in body
    assert 'body_format="wiki"' in body
    assert "storage" in body
    # PlantUML macro for page diagrams, Mermaid forbidden in bodies
    assert "{plantuml}" in body
    assert "@startuml" in body
    assert "Mermaid" in body
    # Search-before-create and read-back verification
    assert "search" in body
    assert "get_pages" in body
    assert "update_page" in body
