import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Request
from sqlalchemy import select

from app.api.deps import DatabaseSession, WorkspaceId
from app.core.errors import AppError, ErrorCode
from app.core.responses import success_response
from app.db.models import JobType, WorkflowTask, WorkflowTaskStatus
from app.db.repositories import JobRepository
from app.schemas.sources import JobRead
from app.services.source_service import expire_source_job

router = APIRouter()


@router.get("/{job_id}")
async def get_job(
    job_id: uuid.UUID,
    request: Request,
    session: DatabaseSession,
    workspace_id: WorkspaceId,
) -> dict[str, object]:
    job = await JobRepository(session, workspace_id).get(job_id)
    if job is None:
        raise AppError(ErrorCode.JOB_FAILED, "任务不存在", status_code=404)
    await expire_source_job(session, job)
    data = JobRead.model_validate(job).model_dump(mode="json")
    if job.type == JobType.SOURCE_PROCESSING:
        task = await session.scalar(
            select(WorkflowTask).where(
                WorkflowTask.workspace_id == workspace_id,
                WorkflowTask.target_id == job_id,
                WorkflowTask.kind == JobType.SOURCE_PROCESSING.value,
                WorkflowTask.is_deleted.is_(False),
            )
        )
        if task is not None:
            data["worker_state"] = task.status.value
            if (task.status == WorkflowTaskStatus.RUNNING and task.lease_expires_at is not None
                    and task.lease_expires_at <= datetime.now(UTC)):
                data["worker_state"] = "lease_expired"
    return success_response(request, data)
