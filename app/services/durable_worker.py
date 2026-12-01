import asyncio
import logging
import os
import socket
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select, text

from app.api.deps import get_embedding_provider
from app.core.config import settings
from app.db.database import get_session_factory
from app.db.models import (
    CollaborationStatus,
    ExpertCollaboration,
    ExpertReply,
    JobType,
    MessageRole,
    ProcessStatus,
    ResearchTask,
    ResearchTaskStatus,
    SolutionRun,
    TrustAction,
    TrustDecisionRecord,
    WorkflowTask,
    WorkflowTaskStatus,
)
from app.db.repositories import MessageRepository, ResearchTaskRepository
from app.services.model_connection_service import workspace_ai_engine
from app.services.research_pipeline import run_research_pipeline
from app.services.research_service import (
    RESEARCH_RESUME_KIND,
    enqueue_research_resume,
    expert_review_skipped,
    lock_research_task,
    research_task_is_terminal,
)
from app.services.solution_pipeline import run_solution_pipeline
from app.services.trust_gate import GATE_POLICY_VERSION, THRESHOLD_VERSION

logger = logging.getLogger(__name__)
# External provider calls are bounded at 120 seconds. Keep the lease valid for
# the whole call so a second worker cannot reclaim the same task mid-render.
LEASE_SECONDS = 360
RETRYABLE_CODES = {
    "MODEL_TEMPORARILY_UNAVAILABLE",
    "VERIFIER_UNAVAILABLE",
    "INTERNAL_ERROR",
    "PRESENTATION_RENDER_FAILED",
    "TENDER_PARSE_TIMEOUT",
    "PROVIDER_UNAVAILABLE",
    "SOURCE_TEMPORARILY_UNAVAILABLE",
}


def worker_identity() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


async def claim_next_task(worker_id: str) -> tuple[uuid.UUID, uuid.UUID, str, uuid.UUID] | None:
    session_factory = get_session_factory()
    async with session_factory() as session:
        now = datetime.now(UTC)
        from app.services.source_task_worker import fail_expired_source_task

        await fail_expired_source_task(session, now)
        await _expire_exhausted_research_resume(session, now)
        statement = (
            select(WorkflowTask)
            .where(
                WorkflowTask.is_deleted.is_(False),
                WorkflowTask.attempt_count < WorkflowTask.max_attempts,
                WorkflowTask.available_at <= now,
                or_(
                    WorkflowTask.status == WorkflowTaskStatus.QUEUED,
                    (
                        (WorkflowTask.status == WorkflowTaskStatus.RUNNING)
                        & (WorkflowTask.lease_expires_at < now)
                    ),
                ),
            )
            .order_by(WorkflowTask.created_at.asc())
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        task = await session.scalar(statement)
        if task is None:
            return None
        task.status = WorkflowTaskStatus.RUNNING
        task.attempt_count += 1
        task.lease_owner = worker_id
        task.heartbeat_at = now
        lease_seconds = (
            settings.source_worker_lease_seconds
            if task.kind == JobType.SOURCE_PROCESSING.value
            else LEASE_SECONDS
        )
        task.lease_expires_at = now + timedelta(seconds=lease_seconds)
        await session.commit()
        return task.id, task.workspace_id, task.kind, task.target_id


async def process_claimed_task(
    task_id: uuid.UUID,
    workspace_id: uuid.UUID,
    kind: str,
    target_id: uuid.UUID,
) -> None:
    if kind == "solution_run":
        session_factory = get_session_factory()
        async with session_factory() as session:
            ai_engine = await workspace_ai_engine(session, workspace_id)
        await run_solution_pipeline(
            target_id,
            workspace_id,
            ai_engine,
            get_embedding_provider(),
            task_id=task_id,
        )
    elif kind == RESEARCH_RESUME_KIND:
        await _run_research_resume(task_id, workspace_id, target_id)
        return
    elif kind == "tender_parse":
        from app.services.tender_task_worker import run_tender_parse_task

        await run_tender_parse_task(task_id, workspace_id, target_id)
    elif kind == JobType.SOURCE_PROCESSING.value:
        from app.services.source_task_worker import run_source_processing_task

        await run_source_processing_task(task_id, workspace_id, target_id)
        return
    elif kind == "open_enrich":
        from app.services.intelligence_task_worker import run_open_enrich_task

        await run_open_enrich_task(task_id, workspace_id, target_id)
    elif kind == "intelligence_search":
        from app.services.intelligence_search_worker import run_intelligence_search_task

        await run_intelligence_search_task(task_id, workspace_id, target_id)
    else:
        from app.services.presentation_worker import run_presentation_task

        await run_presentation_task(task_id, workspace_id, kind, target_id)
    await _reschedule_retryable_failure(task_id, workspace_id)


async def _run_research_resume(
    workflow_id: uuid.UUID, workspace_id: uuid.UUID, research_id: uuid.UUID
) -> None:
    factory = get_session_factory()
    async with factory() as session:
        work = await session.get(WorkflowTask, workflow_id)
        if (
            work is None
            or work.kind != RESEARCH_RESUME_KIND
            or work.workspace_id != workspace_id
            or work.target_id != research_id
            or work.status != WorkflowTaskStatus.RUNNING
            or not work.lease_owner
        ):
            return
        if work.lease_expires_at is None:
            return
        remaining = (work.lease_expires_at - datetime.now(UTC)).total_seconds()
        if remaining <= 5:
            return
        owner = work.lease_owner
        task = await ResearchTaskRepository(session, workspace_id).get(research_id)
        user_id = task.created_by_id if task and not research_task_is_terminal(task) else None
    if user_id:
        try:
            # Stop this attempt before the lease can be picked up by another worker.
            async with asyncio.timeout(min(LEASE_SECONDS - 30, remaining - 5)):
                async with factory() as session:
                    ai_engine = await workspace_ai_engine(session, workspace_id)
                await run_research_pipeline(research_id, workspace_id, user_id, ai_engine)
        except Exception:
            logger.exception("research resume attempt failed: %s", workflow_id)
    async with factory() as session:
        await lock_research_task(session, workspace_id, research_id)
        work = await session.scalar(
            select(WorkflowTask).where(
                WorkflowTask.id == workflow_id,
                WorkflowTask.workspace_id == workspace_id,
                WorkflowTask.lease_owner == owner,
                WorkflowTask.status == WorkflowTaskStatus.RUNNING,
            ).with_for_update()
        )
        if work is None:
            return
        await _finish_research_resume(session, work)


async def _expire_exhausted_research_resume(session, now: datetime) -> None:
    candidate = await session.scalar(
        select(WorkflowTask).where(
            WorkflowTask.kind == RESEARCH_RESUME_KIND,
            WorkflowTask.status == WorkflowTaskStatus.RUNNING,
            WorkflowTask.lease_expires_at <= now,
            WorkflowTask.attempt_count >= WorkflowTask.max_attempts,
            WorkflowTask.is_deleted.is_(False),
        ).limit(1)
    )
    if candidate is None:
        return
    await lock_research_task(session, candidate.workspace_id, candidate.target_id)
    work = await session.scalar(
        select(WorkflowTask).where(
            WorkflowTask.id == candidate.id,
            WorkflowTask.status == WorkflowTaskStatus.RUNNING,
            WorkflowTask.lease_expires_at <= now,
            WorkflowTask.attempt_count >= WorkflowTask.max_attempts,
        ).with_for_update(skip_locked=True).execution_options(populate_existing=True)
    )
    if work:
        await _finish_research_resume(session, work)


async def _finish_research_resume(session, work: WorkflowTask) -> None:
    task = await ResearchTaskRepository(session, work.workspace_id).get(work.target_id)
    if task and task.status == ResearchTaskStatus.COMPLETED:
        work.status = WorkflowTaskStatus.COMPLETED
    elif task and task.status == ResearchTaskStatus.CANCELLED:
        work.status = WorkflowTaskStatus.CANCELLED
    else:
        work.status = WorkflowTaskStatus.FAILED
        work.error_code = (task.error_code if task else None) or "INTERNAL_ERROR"
        work.error_summary = (task.error_summary if task else None) or "研究续跑中断，请重试"
        if task and not research_task_is_terminal(task):
            task.status = ResearchTaskStatus.FAILED
            task.stage = "failed"
            task.error_code = work.error_code
            task.error_summary = work.error_summary
    work.stage = work.status.value
    work.finished_at = datetime.now(UTC)
    work.lease_owner = None
    work.lease_expires_at = None
    await session.commit()


async def _reschedule_retryable_failure(task_id: uuid.UUID, workspace_id: uuid.UUID) -> None:
    session_factory = get_session_factory()
    async with session_factory() as session:
        task = await session.scalar(
            select(WorkflowTask)
            .where(
                WorkflowTask.id == task_id,
                WorkflowTask.workspace_id == workspace_id,
                WorkflowTask.is_deleted.is_(False),
            )
            .with_for_update()
        )
        if task is None or task.status != WorkflowTaskStatus.FAILED:
            return
        if task.error_code not in RETRYABLE_CODES:
            return
        exhausted = task.attempt_count >= task.max_attempts or bool(
            task.deadline_at and task.deadline_at <= datetime.now(UTC)
        )
        if exhausted:
            if task.kind == "solution_run":
                await _finalize_exhausted_solution(session, task)
            return
        task.status = WorkflowTaskStatus.QUEUED
        task.stage = "queued_retry"
        task.available_at = datetime.now(UTC) + timedelta(seconds=2**task.attempt_count)
        task.finished_at = None
        await session.commit()


async def _finalize_exhausted_solution(session, task: WorkflowTask) -> None:
    run = await session.scalar(
        select(SolutionRun).where(
            SolutionRun.id == task.target_id,
            SolutionRun.workspace_id == task.workspace_id,
            SolutionRun.is_deleted.is_(False),
        )
    )
    if run is None:
        return
    latest = await session.scalar(
        select(TrustDecisionRecord)
        .where(
            TrustDecisionRecord.solution_run_id == run.id,
            TrustDecisionRecord.workspace_id == task.workspace_id,
            TrustDecisionRecord.is_deleted.is_(False),
        )
        .order_by(TrustDecisionRecord.version.desc())
        .limit(1)
    )
    if latest is None or "BE05_RETRY_BUDGET_EXHAUSTED" not in latest.reason_codes:
        session.add(
            TrustDecisionRecord(
                workspace_id=task.workspace_id,
                solution_run_id=run.id,
                version=(latest.version + 1 if latest else 1),
                action=TrustAction.REVIEW,
                reason_codes=["BE05_RETRY_BUDGET_EXHAUSTED", task.error_code or "UNKNOWN"],
                gate_policy_version=GATE_POLICY_VERSION,
                threshold_version=THRESHOLD_VERSION,
                decided_by="system",
                decision_details={
                    "attempt_count": task.attempt_count,
                    "deadline_at": task.deadline_at.isoformat() if task.deadline_at else None,
                    "failed_stage": task.stage,
                },
            )
        )
    run.status = ProcessStatus.COMPLETED
    run.stage = "completed"
    run.result = _review_placeholder()
    run.display_text = "方案核验预算已耗尽，已安全转入人工审核，未发布任何企业结论。"
    run.error_code = "TRUST_REVIEW_REQUIRED"
    run.retryable = False
    run.completed_at = datetime.now(UTC)
    task.status = WorkflowTaskStatus.COMPLETED
    task.stage = "completed_review"
    task.finished_at = datetime.now(UTC)
    task.lease_owner = None
    task.lease_expires_at = None
    messages = MessageRepository(session, task.workspace_id)
    if await messages.get_for_solution_run(run.id) is None:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"{task.workspace_id}:session-sequence:{run.session_id}"},
        )
        await messages.create(
            session_id=run.session_id,
            solution_run_id=run.id,
            role=MessageRole.ASSISTANT,
            content=run.display_text,
            sequence=await messages.next_sequence(run.session_id),
        )
    await session.commit()


def _review_placeholder() -> dict:
    return {
        "requirement_understanding": [
            {
                "text": "本次核验在统一预算内未完成，不能作为正式企业结论使用。",
                "boundary": "pending_confirmation",
                "asset_id": None,
                "source_id": None,
            }
        ],
        "initial_recommendations": [],
        "historical_evidence": [],
        "capability_composition": [],
        "prerequisites_and_risks": [],
        "pending_confirmations": [
            {
                "text": "请人工复核证据，或在新的运行中重新生成。",
                "boundary": "pending_confirmation",
                "asset_id": None,
                "source_id": None,
            }
        ],
        "sources": [],
        "suggested_questions": ["是否需要重新运行核验或提交人工审核？"],
    }


def _missing_expert_resume_filters():
    has_reply = (
        select(ExpertReply.id)
        .join(ExpertCollaboration, ExpertCollaboration.id == ExpertReply.collaboration_id)
        .where(
            ExpertReply.research_task_id == ResearchTask.id,
            ExpertReply.workspace_id == ResearchTask.workspace_id,
            ExpertReply.is_deleted.is_(False),
            ExpertCollaboration.research_task_id == ResearchTask.id,
            ExpertCollaboration.workspace_id == ResearchTask.workspace_id,
            ExpertCollaboration.status == CollaborationStatus.SENT,
            ExpertCollaboration.is_deleted.is_(False),
        )
        .correlate(ResearchTask)
        .exists()
    )
    already_queued = (
        select(WorkflowTask.id)
        .where(
            WorkflowTask.kind == RESEARCH_RESUME_KIND,
            WorkflowTask.target_id == ResearchTask.id,
        )
        .correlate(ResearchTask)
        .exists()
    )
    return (
        ResearchTask.is_deleted.is_(False),
        or_(
            ResearchTask.status == ResearchTaskStatus.WAITING_EXPERT,
            (ResearchTask.status == ResearchTaskStatus.RESEARCHING)
            & (ResearchTask.stage == "expert_feedback_received"),
        ),
        has_reply,
        ~already_queued,
    )


async def recover_unqueued_expert_resumes() -> None:
    async with get_session_factory()() as session:
        candidates = await session.execute(
            select(ResearchTask.id, ResearchTask.workspace_id)
            .where(*_missing_expert_resume_filters())
            .order_by(ResearchTask.updated_at)
            .limit(20)
        )
        for task_id, workspace_id in candidates.all():
            await lock_research_task(session, workspace_id, task_id)
            task = await session.scalar(
                select(ResearchTask).where(
                    ResearchTask.id == task_id,
                    ResearchTask.workspace_id == workspace_id,
                    *_missing_expert_resume_filters(),
                )
            )
            if task is not None and not expert_review_skipped(task):
                task.status = ResearchTaskStatus.RESEARCHING
                task.stage = "expert_feedback_received"
                await enqueue_research_resume(session, task)
            await session.commit()


async def run_worker(*, poll_seconds: float = 0.5, once: bool = False) -> None:
    worker_id = worker_identity()
    logger.info("durable worker started: %s", worker_id)
    loop = asyncio.get_running_loop()
    next_recovery = loop.time()
    while True:
        if loop.time() >= next_recovery:
            try:
                await recover_unqueued_expert_resumes()
            except Exception:
                logger.exception("expert resume recovery failed")
            next_recovery = loop.time() + 30
        claimed = await claim_next_task(worker_id)
        if claimed is None:
            if once:
                return
            await asyncio.sleep(poll_seconds)
            continue
        try:
            await process_claimed_task(*claimed)
        except Exception:
            logger.exception("workflow task crashed: %s", claimed[0])
        if once:
            return
