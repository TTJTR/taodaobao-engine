"""Bridge the public source Job to the shared leased workflow queue."""

import asyncio
import uuid
from contextlib import suppress
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update

from app.api.deps import get_feishu_adapter
from app.core.config import settings
from app.core.errors import ErrorCode
from app.db.database import get_session_factory
from app.db.models import (
    JobType,
    ProcessStatus,
    SourcePurpose,
    SourceStatus,
    SourceType,
    WorkflowTask,
    WorkflowTaskStatus,
)
from app.db.repositories import JobRepository, SourceRepository, UserRepository
from app.services.feishu_credentials import feishu_user_token
from app.services.job_runner import run_source_job
from app.services.model_connection_service import workspace_ai_engine


async def _heartbeat(task_id, owner):
    lease = settings.source_worker_lease_seconds
    factory = get_session_factory()
    while True:
        await asyncio.sleep(lease / 3)
        async with factory() as session:
            now = datetime.now(UTC)
            result = await session.execute(update(WorkflowTask).where(
                WorkflowTask.id == task_id, WorkflowTask.lease_owner == owner,
                WorkflowTask.status == WorkflowTaskStatus.RUNNING,
            ).values(heartbeat_at=now, lease_expires_at=now + timedelta(seconds=lease)))
            await session.commit()
            if not result.rowcount:
                return


async def run_source_processing_task(
    task_id: uuid.UUID, workspace_id: uuid.UUID, job_id: uuid.UUID
):
    async with get_session_factory()() as session:
        task = await session.get(WorkflowTask, task_id)
        if (task is None or task.workspace_id != workspace_id or task.target_id != job_id
                or task.status != WorkflowTaskStatus.RUNNING or not task.lease_owner):
            return
        owner = task.lease_owner
        job = await JobRepository(session, workspace_id).get(job_id)
        source = (
            await SourceRepository(session, workspace_id).get(job.target_id)
            if job is not None
            else None
        )
        if source is None:
            await _fail_task(session, task, "资料已删除或任务不可用")
            return
        source_id = source.id
        adapter = access_token = engine = error = model_error = None
        try:
            if source.type == SourceType.FEISHU_DOC and not source.content:
                adapter = get_feishu_adapter()
                actor_id = uuid.UUID(task.payload.get("actor_id") or str(source.imported_by_id))
                actor = await UserRepository(session, workspace_id).get(actor_id)
                if actor is None:
                    raise ValueError("导入者账号已不可用")
                access_token = feishu_user_token(actor, adapter)
        except Exception as exc:
            error = exc
        if source.purpose != SourcePurpose.CUSTOMER_PROFILE and error is None:
            try:
                engine = await workspace_ai_engine(session, workspace_id)
            except Exception as exc:
                model_error = exc

    heartbeat = asyncio.create_task(_heartbeat(task_id, owner))
    try:
        await run_source_job(
            job_id,
            source_id,
            workspace_id,
            adapter,
            engine,
            access_token,
            task_id=task_id,
            lease_owner=owner,
            bootstrap_error=error,
            extraction_error=model_error,
        )
    finally:
        heartbeat.cancel()
        with suppress(asyncio.CancelledError):
            await heartbeat


async def fail_expired_source_task(session, now):
    task = await session.scalar(select(WorkflowTask).where(
        WorkflowTask.kind == JobType.SOURCE_PROCESSING.value, WorkflowTask.is_deleted.is_(False),
        WorkflowTask.status == WorkflowTaskStatus.RUNNING, WorkflowTask.lease_expires_at <= now,
        WorkflowTask.attempt_count >= WorkflowTask.max_attempts,
    ).limit(1).with_for_update(skip_locked=True))
    if task is not None:
        await _fail_task(session, task, "资料处理多次中断，请重新处理，已完成的分块会保留。")


async def _fail_task(session, task, summary):
    task.status = WorkflowTaskStatus.FAILED
    task.stage = "failed"
    task.error_code = ErrorCode.SOURCE_TEMPORARILY_UNAVAILABLE.value
    task.error_summary = summary
    task.finished_at = datetime.now(UTC)
    task.lease_owner = None
    task.lease_expires_at = None
    job = await JobRepository(session, task.workspace_id).get(task.target_id)
    if job is not None and job.status in {ProcessStatus.PENDING, ProcessStatus.RUNNING}:
        job.status = ProcessStatus.FAILED
        job.stage = task.stage
        job.error_code = task.error_code
        job.error_summary = summary
        job.finished_at = task.finished_at
        source = await SourceRepository(session, task.workspace_id).get(job.target_id)
        if source is not None:
            source.status = SourceStatus.FAILED
    await session.commit()
