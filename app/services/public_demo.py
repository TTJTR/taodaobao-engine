"""Authorize guest writes only on private resources owned by this identity."""

from uuid import UUID

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import AppError, ErrorCode
from app.db.models import RehearsalSession, ResearchTask, Session, User

_PRIVATE = {
    "sessions": (Session, {"turns", "explore"}),
    "research-tasks": (
        ResearchTask,
        {"retry", "cancel", "manual-expert-answer", "continue-without-expert"},
    ),
    "rehearsals": (RehearsalSession, {"start", "turns", "complete"}),
}


def is_public_demo(user: User) -> bool:
    return user.feishu_user_id.startswith(
        ("demo-judge:", "public-demo:", "public-guest:", "visitor:", "guest:")
    )


def allowed_request(method: str, path: str) -> bool:
    """Path is relative to the API prefix. Ownership is checked separately."""
    if method in {"GET", "HEAD", "OPTIONS"}:
        return True
    if method != "POST":
        return False
    if path == "/auth/logout" or path in {"/sessions", "/research-tasks", "/rehearsals"}:
        return True
    parts = path.split("/")
    if len(parts) != 4 or parts[0] or parts[1] not in _PRIVATE:
        return False
    try:
        UUID(parts[2])
    except ValueError:
        return False
    return parts[3] in _PRIVATE[parts[1]][1]


async def enforce_public_demo(request: Request, session: AsyncSession, user: User) -> None:
    if not is_public_demo(user):
        return
    path = request.url.path.removeprefix(request.scope.get("root_path", "")).removeprefix(
        settings.api_prefix
    )
    if not allowed_request(request.method, path):
        raise AppError(
            ErrorCode.PUBLIC_DEMO_FORBIDDEN,
            "访客仅可查看共享资料。请使用飞书成员账号执行此操作。",
            status_code=403,
        )
    if request.method != "POST":
        return
    parts = path.split("/")
    if len(parts) != 4:
        return
    model = _PRIVATE[parts[1]][0]
    owned = await session.scalar(
        select(model.id).where(
            model.workspace_id == user.workspace_id,
            model.id == UUID(parts[2]),
            model.created_by_id == user.id,
            model.is_deleted.is_(False),
        )
    )
    if owned is None:
        raise AppError(
            ErrorCode.PUBLIC_DEMO_FORBIDDEN, "访客只能操作自己的会话、研究和演练。", status_code=403
        )
