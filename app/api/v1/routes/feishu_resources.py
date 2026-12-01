from typing import Literal

import httpx
from fastapi import APIRouter, Depends, Query, Request

from app.api.deps import (
    CurrentUser,
    DatabaseSession,
    FeishuAdapterDependency,
    WorkspaceId,
    get_feishu_adapter,
)
from app.core.errors import AppError, ErrorCode
from app.core.idempotency import require_idempotency_key
from app.core.responses import success_response
from app.schemas.v1 import FeishuResourceRead
from app.services.bitable_sync_service import BitableSyncService
from app.services.feishu_credentials import feishu_user_token

router = APIRouter()


def _connection(user, adapter=None):
    if adapter is None:
        return {"enabled": False, "connected": False, "degraded": True, "status": "unavailable"}
    if not (user.feishu_access_token or user.feishu_refresh_token):
        status = "reauth_required" if user.feishu_token_expires_at else "not_authorized"
        return {"enabled": True, "connected": False, "degraded": True, "status": status}
    degraded = getattr(adapter, "degraded", False)
    return {"enabled": True, "connected": not degraded, "degraded": degraded,
            "status": "temporarily_unavailable" if degraded else "connected"}


@router.get("/bitable/sync-status")
async def get_bitable_sync_status(
    request: Request,
    session: DatabaseSession,
    current_user: CurrentUser,
    workspace_id: WorkspaceId,
) -> dict[str, object]:
    try:
        adapter = get_feishu_adapter()
    except AppError as exc:
        if exc.code != ErrorCode.PROVIDER_UNAVAILABLE:
            raise
        return success_response(request, {"configured": False, **_connection(current_user)})
    connection = _connection(current_user, adapter)
    if not connection["connected"]:
        return success_response(request, {"configured": False, **connection})
    result = BitableSyncService(
        session,
        workspace_id,
        adapter,
        feishu_user_token(current_user, adapter),
    ).sync_status()
    return success_response(request, {**result, **connection})


@router.post("/bitable/sync-daily")
async def sync_daily_to_bitable(
    request: Request,
    session: DatabaseSession,
    current_user: CurrentUser,
    workspace_id: WorkspaceId,
    adapter: FeishuAdapterDependency,
    _: str = Depends(require_idempotency_key),
) -> dict[str, object]:
    try:
        result = await BitableSyncService(
            session,
            workspace_id,
            adapter,
            feishu_user_token(current_user, adapter),
        ).sync_daily()
    except AppError:
        raise
    except Exception as exc:
        raise AppError(
            ErrorCode.SOURCE_TEMPORARILY_UNAVAILABLE,
            "多维表格同步失败，请检查应用权限或重新进行飞书授权",
            status_code=503,
            retryable=True,
            details={"reason": str(exc)[:500]},
        ) from exc
    return success_response(request, result)


@router.get("/resources")
async def list_feishu_resources(
    request: Request,
    current_user: CurrentUser,
    resource_type: Literal["document", "minute"] = Query(alias="type"),
    page_token: str | None = Query(default=None, max_length=512),
) -> dict[str, object]:
    empty = {"items": [], "next_page_token": None}
    try:
        adapter = get_feishu_adapter()
    except AppError as exc:
        if exc.code != ErrorCode.PROVIDER_UNAVAILABLE:
            raise
        return success_response(request, {**empty, **_connection(current_user)})
    connection = _connection(current_user, adapter)
    if connection["status"] in {"not_authorized", "reauth_required"}:
        return success_response(request, {**empty, **connection})
    try:
        items, next_page_token = await adapter.list_resources(
            resource_type, feishu_user_token(current_user, adapter), page_token
        )
    except AppError as exc:
        if exc.code != ErrorCode.FEISHU_AUTH_EXPIRED:
            raise
        return success_response(request, {**empty, "enabled": True, "connected": False,
                                          "degraded": True, "status": "reauth_required"})
    except httpx.HTTPError:
        if getattr(adapter, "degraded", False):
            return success_response(request, {**empty, **_connection(current_user, adapter)})
        return success_response(request, {**empty, "enabled": True, "connected": False,
                                          "degraded": True, "status": "request_rejected"})
    return success_response(
        request,
        {
            "items": [
                FeishuResourceRead.model_validate(item, from_attributes=True).model_dump(
                    mode="json"
                )
                for item in items
            ],
            "next_page_token": next_page_token,
            **_connection(current_user, adapter),
        },
    )
