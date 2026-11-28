import uuid
from typing import Annotated
from urllib.parse import unquote

from fastapi import APIRouter, Depends, Header, Query, Request, status

from app.api.deps import (
    CurrentUser,
    DatabaseSession,
    FeishuAdapterDependency,
    WorkspaceId,
)
from app.core.config import settings
from app.core.errors import AppError, ErrorCode
from app.core.idempotency import IdempotencyRoute, require_idempotency_key
from app.core.responses import success_response
from app.db.models import ProcessStatus, SourcePurpose, SourceStatus
from app.schemas.sources import (
    ImportLinkRequest,
    ImportTextRequest,
    SourceRead,
    UpdateSourceRequest,
)
from app.services.source_files import MAX_SOURCE_FILE_BYTES
from app.services.source_service import SourceService


class SourceRoute(IdempotencyRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()
        if not self.path.endswith("/upload"):
            return handler

        async def limited_upload(request: Request):
            received = 0

            async def receive():
                nonlocal received
                message = await request.receive()
                received += len(message.get("body", b""))
                if received > MAX_SOURCE_FILE_BYTES:
                    raise AppError(
                        ErrorCode.VALIDATION_FAILED, "资料文件不能超过 10 MiB", status_code=413
                    )
                return message

            return await handler(Request(request.scope, receive=receive))

        return limited_upload


router = APIRouter(route_class=SourceRoute)


def _source_view(source, job=None) -> dict:
    data = SourceRead.model_validate(source).model_dump(mode="json")
    if job:
        data["processing_job_id"] = str(job.id)
        data["processing_error"] = job.error_summary if job.status == ProcessStatus.FAILED else None
    return data


@router.post("/import-link", status_code=status.HTTP_202_ACCEPTED)
async def import_link(
    payload: ImportLinkRequest,
    request: Request,
    session: DatabaseSession,
    current_user: CurrentUser,
    workspace_id: WorkspaceId,
    _adapter: FeishuAdapterDependency,
    _: str = Depends(require_idempotency_key),
) -> dict[str, object]:
    result = await SourceService(session, workspace_id, current_user.id).import_link(
        url=str(payload.url),
        purpose=payload.purpose,
        customer_profile_id=payload.customer_profile_id,
    )
    return success_response(
        request,
        {
            "job_id": str(result.job.id),
            "target_id": str(result.source.id),
            "status": result.job.status.value,
            "poll_after_ms": 1000,
        },
    )


@router.post("/import-text", status_code=status.HTTP_202_ACCEPTED)
async def import_text(
    payload: ImportTextRequest,
    request: Request,
    session: DatabaseSession,
    current_user: CurrentUser,
    workspace_id: WorkspaceId,
    demo_header: Annotated[str | None, Header(alias="X-Demo-Data")] = None,
    _: str = Depends(require_idempotency_key),
) -> dict[str, object]:
    is_demo = (demo_header or "").strip().lower() in {"1", "true", "yes"}
    if is_demo and not settings.enable_demo_data:
        raise AppError(
            ErrorCode.PROVIDER_UNAVAILABLE,
            "演示资料导入未启用",
            status_code=503,
        )
    result = await SourceService(session, workspace_id, current_user.id).import_text(
        title=payload.title,
        content=payload.content,
        purpose=payload.purpose,
        customer_profile_id=payload.customer_profile_id,
        is_demo=is_demo,
    )
    return success_response(
        request,
        {
            "job_id": str(result.job.id),
            "target_id": str(result.source.id),
            "status": result.job.status.value,
            "poll_after_ms": 1000,
        },
    )


@router.post("/upload", status_code=status.HTTP_202_ACCEPTED)
async def upload_source(
    request: Request,
    session: DatabaseSession,
    current_user: CurrentUser,
    workspace_id: WorkspaceId,
    purpose: SourcePurpose,
    filename: Annotated[str, Header(alias="X-File-Name", min_length=1, max_length=1500)],
    title: Annotated[str | None, Query(max_length=200)] = None,
    customer_profile_id: uuid.UUID | None = None,
    _: str = Depends(require_idempotency_key),
) -> dict[str, object]:
    result = await SourceService(session, workspace_id, current_user.id).import_file(
        title=title, filename=unquote(filename), mime_type=request.headers.get("content-type", ""),
        payload=await request.body(), purpose=purpose, customer_profile_id=customer_profile_id,
    )
    return success_response(
        request,
        {
            "job_id": str(result.job.id),
            "target_id": str(result.source.id),
            "status": result.job.status.value,
            "poll_after_ms": 1000,
        },
    )


@router.get("")
async def list_sources(
    request: Request,
    session: DatabaseSession,
    current_user: CurrentUser,
    workspace_id: WorkspaceId,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    keyword: Annotated[str | None, Query(max_length=200)] = None,
    status_filter: Annotated[SourceStatus | None, Query(alias="status")] = None,
    purpose: SourcePurpose | None = None,
) -> dict[str, object]:
    service = SourceService(session, workspace_id, current_user.id)
    items, total = await service.list_sources(
        page=page,
        page_size=page_size,
        keyword=keyword,
        status=status_filter,
        purpose=purpose,
    )
    jobs = await service.latest_jobs([item.id for item in items])
    return success_response(
        request,
        {
            "items": [_source_view(item, jobs.get(item.id)) for item in items],
            "page": page,
            "page_size": page_size,
            "total": total,
            "has_more": page * page_size < total,
        },
    )


@router.get("/{source_id}")
async def get_source(
    source_id: uuid.UUID,
    request: Request,
    session: DatabaseSession,
    current_user: CurrentUser,
    workspace_id: WorkspaceId,
) -> dict[str, object]:
    service = SourceService(session, workspace_id, current_user.id)
    source = await service.get(source_id)
    jobs = await service.latest_jobs([source_id])
    return success_response(request, _source_view(source, jobs.get(source_id)))


@router.delete("/{source_id}")
async def delete_source(
    source_id: uuid.UUID,
    request: Request,
    session: DatabaseSession,
    current_user: CurrentUser,
    workspace_id: WorkspaceId,
    _: str = Depends(require_idempotency_key),
) -> dict[str, object]:
    await SourceService(session, workspace_id, current_user.id).delete(source_id)
    return success_response(request, {"success": True})


@router.patch("/{source_id}")
async def update_source(
    source_id: uuid.UUID,
    payload: UpdateSourceRequest,
    request: Request,
    session: DatabaseSession,
    current_user: CurrentUser,
    workspace_id: WorkspaceId,
    _: str = Depends(require_idempotency_key),
) -> dict[str, object]:
    source, _job = await SourceService(session, workspace_id, current_user.id).update(
        source_id,
        title=payload.title,
        purpose=payload.purpose,
        tags=payload.tags,
    )
    return success_response(request, _source_view(source, _job))


@router.post("/{source_id}/refresh", status_code=status.HTTP_202_ACCEPTED)
async def refresh_source(
    source_id: uuid.UUID,
    request: Request,
    session: DatabaseSession,
    current_user: CurrentUser,
    workspace_id: WorkspaceId,
    _adapter: FeishuAdapterDependency,
    _: str = Depends(require_idempotency_key),
) -> dict[str, object]:
    result = await SourceService(session, workspace_id, current_user.id).refresh(source_id)
    return success_response(
        request,
        {"job_id": str(result.job.id), "target_id": str(result.source.id), "status": "pending"},
    )


@router.post("/{source_id}/retry", status_code=status.HTTP_202_ACCEPTED)
async def retry_source(
    source_id: uuid.UUID,
    request: Request,
    session: DatabaseSession,
    current_user: CurrentUser,
    workspace_id: WorkspaceId,
    _: str = Depends(require_idempotency_key),
) -> dict[str, object]:
    result = await SourceService(session, workspace_id, current_user.id).retry(source_id)
    return success_response(
        request,
        {"job_id": str(result.job.id), "target_id": str(result.source.id), "status": "pending"},
    )
