from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.core.errors import AppError, ErrorCode
from app.db.database import get_session_factory
from app.db.models import User
from app.integrations.feishu import FeishuRefreshRejected, LiveFeishuAdapter, ManagedFeishuToken


def feishu_user_token(user, adapter):
    if not isinstance(adapter, LiveFeishuAdapter):
        return user.feishu_access_token
    user_id, workspace_id = user.id, user.workspace_id

    async def resolve(rejected_token=None):
        async with get_session_factory()() as session:
            query = select(User).where(User.id == user_id, User.workspace_id == workspace_id,
                                       User.is_deleted.is_(False))
            connection = await session.scalar(query)
            if connection and rejected_token is None and _usable(connection):
                return connection.feishu_access_token
            connection = await session.scalar(
                query.with_for_update().execution_options(populate_existing=True)
            )
            if (
                connection
                and _usable(connection)
                and connection.feishu_access_token != rejected_token
            ):
                return connection.feishu_access_token
            if not connection or not connection.feishu_refresh_token:
                raise _reauth()
            try:
                token = await adapter.refresh_access_token(connection.feishu_refresh_token)
            except FeishuRefreshRejected as exc:
                connection.feishu_refresh_token = None
                connection.feishu_access_token = None
                connection.feishu_token_expires_at = datetime.now(UTC)
                await session.commit()
                raise _reauth() from exc
            connection.feishu_access_token = token.access_token
            connection.feishu_refresh_token = token.refresh_token
            connection.feishu_token_expires_at = token.expires_at
            await session.commit()
            return token.access_token

    return ManagedFeishuToken(user.feishu_access_token or "", resolve)


def _usable(user):
    return bool(user.feishu_access_token and (
        user.feishu_token_expires_at is None
        or user.feishu_token_expires_at > datetime.now(UTC) + timedelta(minutes=5)
    ))


def _reauth():
    return AppError(ErrorCode.FEISHU_AUTH_EXPIRED, "请重新授权飞书", status_code=401,
                    details={"status": "reauth_required"})
