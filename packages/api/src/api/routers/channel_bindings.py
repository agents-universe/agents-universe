"""Group → conversation binding CRUD (Settings → 外部集成 → 群绑定).

Binds an external group (QQ group_openid / WeCom chatid) to a project
conversation owned by the binding owner. The conversation itself is
auto-created by the inbound pipeline on first message (sticky); this
router only manages the mapping and its agent/enable flags.
"""
from __future__ import annotations

import logging
import re

from fastapi import APIRouter, Depends, Path
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.database import get_db
from api.dependencies.auth import UserInfo, get_current_user, is_project_manager
from api.errors import api_error
from api.models.channel_app import ChannelApp
from api.models.channel_binding import ChannelBinding
from api.models.project import Project

router = APIRouter(prefix="/api/channel/bindings", tags=["channel-bindings"])

_log = logging.getLogger("agents_universe.channel_bindings")

_GROUP_ID_RE = re.compile(r"^[A-Za-z0-9_\-:@.]{1,100}$")


class ChannelBindingBody(BaseModel):
    channel_app_id: str = Field(max_length=36)
    project_id: str = Field(max_length=36)
    external_group_id: str = Field(max_length=100)
    display_name: str | None = Field(None, max_length=255)
    agent_slug: str | None = Field(None, max_length=100)
    inbound_enabled: bool = True
    trigger_on_mention: bool = True
    enabled: bool = True

    @field_validator("external_group_id")
    @classmethod
    def _check_group_id(cls, value: str) -> str:
        value = value.strip()
        if not _GROUP_ID_RE.match(value):
            raise ValueError(
                "external_group_id must be 1-100 chars of [A-Za-z0-9_\\-:@.]"
            )
        return value


def _to_public(row: ChannelBinding) -> dict:
    return {
        "channel_binding_id": row.channel_binding_id,
        "channel_app_id": row.channel_app_id,
        "project_id": row.project_id,
        "external_group_id": row.external_group_id,
        "display_name": row.display_name,
        "agent_slug": row.agent_slug,
        "conversation_id": row.conversation_id,
        "inbound_enabled": row.inbound_enabled,
        "trigger_on_mention": row.trigger_on_mention,
        "enabled": row.enabled,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


async def _get_owned(db: AsyncSession, user_id: str, binding_id: str) -> ChannelBinding:
    result = await db.execute(
        select(ChannelBinding).where(
            ChannelBinding.channel_binding_id == binding_id,
            ChannelBinding.user_id == user_id,
        )
    )
    row = result.scalar_one_or_none()
    if not row:
        raise api_error(404, "CHANNEL_BINDING_NOT_FOUND", "Channel binding not found")
    return row


async def _authorize_target(
    db: AsyncSession, user_id: str, body: ChannelBindingBody
) -> tuple[ChannelApp, Project]:
    """The app must be owned by the caller; the project managed by them."""
    app_row = (
        await db.execute(
            select(ChannelApp).where(
                ChannelApp.channel_app_id == body.channel_app_id,
                ChannelApp.user_id == user_id,
            )
        )
    ).scalar_one_or_none()
    if app_row is None:
        raise api_error(404, "CHANNEL_APP_NOT_FOUND", "Channel app not found")

    project = (
        await db.execute(
            select(Project).where(Project.project_id == body.project_id)
        )
    ).scalar_one_or_none()
    if project is None:
        raise api_error(404, "PROJECT_NOT_FOUND", "Project not found")
    if not await is_project_manager(db, project, user_id):
        raise api_error(403, "PROJECT_FORBIDDEN", "Not allowed to manage this project")
    return app_row, project


async def _validate_agent_slug(
    db: AsyncSession, project_id: str, agent_slug: str | None
) -> None:
    """Agent must exist as a global row or a row scoped to this project.

    Same-slug shadowing: the project-scoped row wins (publish's scope
    order); a foreign project's row is rejected so its FK never lands in
    this project's conversation.
    """
    if not agent_slug:
        return
    from api.models.agent import Agent
    from api.services.publish import _publish_agent_scope_order

    result = await db.execute(
        select(Agent)
        .where(Agent.slug == agent_slug)
        .order_by(_publish_agent_scope_order())
    )
    agent = result.scalars().first()
    if agent is None or (
        agent.project_id is not None and agent.project_id != project_id
    ):
        raise api_error(404, "AGENT_NOT_FOUND", "Agent not found")


@router.get("")
async def list_channel_bindings(
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    result = await db.execute(
        select(ChannelBinding)
        .where(ChannelBinding.user_id == current_user.user_id)
        .order_by(ChannelBinding.created_at.desc())
    )
    return [_to_public(row) for row in result.scalars().all()]


@router.post("")
async def create_channel_binding(
    body: ChannelBindingBody = ...,
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    user_id = current_user.user_id
    await _authorize_target(db, user_id, body)
    await _validate_agent_slug(db, body.project_id, body.agent_slug)

    row = ChannelBinding(
        channel_app_id=body.channel_app_id,
        user_id=user_id,
        project_id=body.project_id,
        external_group_id=body.external_group_id,
        display_name=body.display_name or body.external_group_id,
        agent_slug=body.agent_slug,
        inbound_enabled=body.inbound_enabled,
        trigger_on_mention=body.trigger_on_mention,
        enabled=body.enabled,
    )
    db.add(row)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise api_error(
            409, "CHANNEL_BINDING_EXISTS",
            "This group is already bound to the app",
        )
    await db.refresh(row)
    return _to_public(row)


@router.put("/{channel_binding_id}")
async def update_channel_binding(
    body: ChannelBindingBody = ...,
    channel_binding_id: str = Path(max_length=36),
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    row = await _get_owned(db, current_user.user_id, channel_binding_id)
    await _authorize_target(db, current_user.user_id, body)
    await _validate_agent_slug(db, body.project_id, body.agent_slug)

    moving = (
        body.channel_app_id != row.channel_app_id
        or body.external_group_id != row.external_group_id
    )
    row.channel_app_id = body.channel_app_id
    row.project_id = body.project_id
    row.external_group_id = body.external_group_id
    row.display_name = body.display_name or body.external_group_id
    row.agent_slug = body.agent_slug
    row.inbound_enabled = body.inbound_enabled
    row.trigger_on_mention = body.trigger_on_mention
    row.enabled = body.enabled
    # Re-targeting the group/app invalidates the sticky conversation —
    # the next inbound message creates (or finds) the right one.
    if moving:
        row.conversation_id = None

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise api_error(
            409, "CHANNEL_BINDING_EXISTS",
            "This group is already bound to the app",
        )
    await db.refresh(row)
    return _to_public(row)


@router.delete("/{channel_binding_id}")
async def delete_channel_binding(
    channel_binding_id: str = Path(max_length=36),
    db: AsyncSession = Depends(get_db),
    current_user: UserInfo = Depends(get_current_user),
):
    row = await _get_owned(db, current_user.user_id, channel_binding_id)
    await db.delete(row)
    await db.commit()
    return {"deleted": channel_binding_id}
