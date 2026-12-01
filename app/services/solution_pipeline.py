import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta

from pydantic import ValidationError
from sqlalchemy import select, text

from app.ai.embedding import EmbeddingProvider
from app.ai.model_client import ModelClientError
from app.ai.token_budget import ACTIVE_TOKEN_BUDGET, BudgetExceededError, TokenBudget
from app.contracts.ai import AIEngine
from app.core.config import settings
from app.core.errors import AppError, ErrorCode
from app.db.database import get_session_factory
from app.db.models import (
    ClaimRecord,
    CustomerProfile,
    MessageRole,
    ProcessStatus,
    ProfileStatus,
    RetrievalSnapshotRecord,
    TrustAction,
    WorkflowTask,
    WorkflowTaskStatus,
)
from app.db.repositories import MessageRepository, SolutionRunRepository
from app.schemas.trust import SolutionV2Payload
from app.services.ai_harness import run_validated_generation
from app.services.ai_payload_adapter import (
    build_solution_context,
    normalize_retrieval_snapshot,
    normalize_solution_v2_result,
)
from app.services.ai_run_service import persist_last_ai_run
from app.services.matrix_origin import current_matrix_origins, include_matrix_evidence
from app.services.retrieval_service import RetrievalService
from app.services.trust_gate import TrustPersistenceService, build_safe_solution

logger = logging.getLogger(__name__)


async def run_solution_pipeline(
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
    ai_engine: AIEngine,
    embedding_provider: EmbeddingProvider | None = None,
    *,
    task_id: uuid.UUID | None = None,
    delay_seconds: float = 0,
) -> None:
    session_factory = get_session_factory()
    async with session_factory() as session:
        runs = SolutionRunRepository(session, workspace_id)
        messages = MessageRepository(session, workspace_id)
        run = await runs.get(run_id)
        task = await _get_task(session, workspace_id, task_id)
        if run is None or run.status == ProcessStatus.COMPLETED:
            await _finish_task(session, task)
            return
        previous_usage = (run.retrieval_snapshot or {}).get("resource_usage")
        budget = TokenBudget(previous=previous_usage)
        token = ACTIVE_TOKEN_BUDGET.set(budget)
        try:
            now = datetime.now(UTC)
            run.status = ProcessStatus.RUNNING
            run.deadline_at = run.deadline_at or now + timedelta(
                seconds=settings.solution_deadline_seconds
            )
            run.attempt_count += 1
            await _set_stage(session, run, task, "retrieving")
            if delay_seconds:
                await asyncio.sleep(delay_seconds)
            request_message = await messages.get(run.request_message_id)
            if request_message is None:
                raise RuntimeError("request message is missing")

            await _require_current_profile(session, workspace_id, run.profile_snapshot)
            solution_context = build_solution_context(request_message.content, run.profile_snapshot)
            external_context = (run.retrieval_snapshot or {}).get("external_context")
            origins = []
            if external_context:
                matrix = external_context.get("response_matrix") or {}
                if matrix.get("id"):
                    current = await current_matrix_origins(session, workspace_id, matrix["id"])
                    origins = [
                        origin
                        for origin in matrix.get("approved_evidence", [])
                        if origin in current
                    ]
                    # Only approved, reproducible excerpts are offered for numeric commitments.
                    matrix = {"id": matrix["id"], "approved_evidence": origins[:20]}
                    external_context = {**external_context, "response_matrix": matrix}
                solution_context["external_context"] = external_context
            solution_context.update(
                {
                    "schema_version": "solution-v2",
                    "trace_id": run.trace_id,
                    "deadline_at": run.deadline_at.isoformat(),
                    "trust_deadline_seconds": settings.solution_deadline_seconds,
                    "retry_budget": max(0, 3 - run.attempt_count),
                }
            )
            conversation = await messages.list_for_session(run.session_id)
            solution_context["conversation_history"] = [
                {"role": item.role.value, "content": item.content} for item in conversation[-20:]
            ]
            remaining = _remaining_seconds(run.deadline_at)
            async with asyncio.timeout(remaining):
                raw_snapshot = await RetrievalService(session, workspace_id).retrieve(
                    request_message.content,
                    embedding_provider=embedding_provider,
                )
            persist_last_ai_run(
                session,
                workspace_id,
                ai_engine,
                target_type="solution_run",
                target_id=run.id,
                input_summary={"stage": "search_intent"},
                trace_id=run.trace_id,
            )
            if origins:
                raw_snapshot = include_matrix_evidence(raw_snapshot, origins)
            ai_snapshot = normalize_retrieval_snapshot(raw_snapshot)
            run.retrieval_snapshot = (
                {**ai_snapshot, "external_context": external_context}
                if external_context
                else ai_snapshot
            )
            _persist_token_usage(run, budget)
            await _persist_retrieval_snapshot(
                session,
                workspace_id=workspace_id,
                run=run,
                raw_snapshot=raw_snapshot,
            )
            await _set_stage(session, run, task, "generating")

            async def generate(feedback):
                context = solution_context
                if feedback:
                    context = {
                        **solution_context,
                        "external_context": {
                            **(solution_context.get("external_context") or {}),
                            "output_repair": feedback,
                        },
                    }
                return await ai_engine.generate_solution(context, ai_snapshot)

            async with asyncio.timeout(_remaining_seconds(run.deadline_at)):
                payload = await run_validated_generation(generate, _validate_candidate)
            await _set_stage(session, run, task, "verifying")
            persist_last_ai_run(
                session,
                workspace_id,
                ai_engine,
                target_type="solution_run",
                target_id=run.id,
                input_summary={"stage": "generate_verify_revise"},
                trace_id=run.trace_id,
            )

            await _set_stage(session, run, task, "gating")
            await _require_current_profile(session, workspace_id, run.profile_snapshot)
            decision = await TrustPersistenceService(session, workspace_id).persist_and_gate(
                run, payload, {**raw_snapshot, "external_context": external_context}
            )
            claims = list(
                (
                    await session.scalars(
                        select(ClaimRecord).where(
                            ClaimRecord.workspace_id == workspace_id,
                            ClaimRecord.solution_run_id == run.id,
                            ClaimRecord.candidate_version == run.result_version,
                            ClaimRecord.is_deleted.is_(False),
                        )
                    )
                ).all()
            )
            run.result = build_safe_solution(payload, decision, claims)
            run.display_text = _display_text(decision.action)
            run.status = ProcessStatus.COMPLETED
            run.stage = "completed"
            run.error_code = (
                ErrorCode.TRUST_GATE_BLOCKED.value
                if decision.action == TrustAction.BLOCK
                else ErrorCode.TRUST_REVIEW_REQUIRED.value
                if decision.action == TrustAction.REVIEW
                else None
            )
            run.retryable = False
            run.completed_at = datetime.now(UTC)
            if await messages.get_for_solution_run(run.id) is None:
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                    {"key": f"{workspace_id}:session-sequence:{run.session_id}"},
                )
                await messages.create(
                    session_id=run.session_id,
                    solution_run_id=run.id,
                    role=MessageRole.ASSISTANT,
                    content=run.display_text,
                    sequence=await messages.next_sequence(run.session_id),
                )
            _persist_token_usage(run, budget)
            await _finish_task(session, task)
            await session.commit()
        except Exception as exc:
            logger.exception(
                "quick solution pipeline failed run_id=%s stage=%s attempt=%s",
                run_id,
                getattr(run, "stage", "unknown"),
                getattr(run, "attempt_count", "unknown"),
            )
            await session.rollback()
            run = await runs.get(run_id)
            task = await _get_task(session, workspace_id, task_id)
            if run is None:
                return
            _persist_token_usage(run, budget)
            error_code, retryable = _classify_error(exc, run.stage)
            run.status = ProcessStatus.FAILED
            run.stage = "failed"
            run.error_code = error_code.value
            run.retryable = retryable and run.attempt_count < 3
            run.completed_at = datetime.now(UTC)
            if task is not None:
                task.status = WorkflowTaskStatus.FAILED
                task.stage = "failed"
                task.error_code = error_code.value
                task.error_summary = type(exc).__name__
                task.finished_at = datetime.now(UTC)
                task.lease_owner = None
                task.lease_expires_at = None
            await session.commit()

        finally:
            ACTIVE_TOKEN_BUDGET.reset(token)


def _persist_token_usage(run, budget: TokenBudget) -> None:
    usage = budget.resource_usage()
    if usage["provider_requests"]:
        run.retrieval_snapshot = {
            **(run.retrieval_snapshot or {}),
            "resource_usage": usage,
        }


async def _set_stage(session, run, task, stage: str) -> None:
    run.stage = stage
    if task is not None:
        task.stage = stage
        now = datetime.now(UTC)
        task.heartbeat_at = now
        task.lease_expires_at = now + timedelta(seconds=180)
    await session.commit()


async def _persist_retrieval_snapshot(session, *, workspace_id, run, raw_snapshot) -> None:
    """Persist one mutable candidate snapshot per run version.

    A retry keeps the same ``result_version``. Reusing the existing row avoids a
    unique-key failure after a previous attempt committed the retrieval stage.
    """
    record = await session.scalar(
        select(RetrievalSnapshotRecord).where(
            RetrievalSnapshotRecord.workspace_id == workspace_id,
            RetrievalSnapshotRecord.solution_run_id == run.id,
            RetrievalSnapshotRecord.version == run.result_version,
            RetrievalSnapshotRecord.is_deleted.is_(False),
        )
    )
    items = [
        *raw_snapshot.get("experiences", []),
        *raw_snapshot.get("capabilities", []),
    ]
    values = {
        "snapshot_data": raw_snapshot,
        "source_versions": {item["source_id"]: item.get("source_version") for item in items},
        "permission_snapshot": {
            item["source_id"]: (
                {"import_scope": scope}
                if (scope := (item.get("source_snapshot") or {}).get("import_scope"))
                else {
                    "status": item.get("permission_status"),
                    "checked_at": item.get("permission_checked_at"),
                }
            )
            for item in items
        },
        "embedding_version": _embedding_version(raw_snapshot),
    }
    if record is None:
        session.add(
            RetrievalSnapshotRecord(
                workspace_id=workspace_id,
                solution_run_id=run.id,
                version=run.result_version,
                **values,
            )
        )
        return
    for key, value in values.items():
        setattr(record, key, value)


async def _get_task(session, workspace_id, task_id):
    if task_id is None:
        return None
    return await session.scalar(
        select(WorkflowTask).where(
            WorkflowTask.id == task_id,
            WorkflowTask.workspace_id == workspace_id,
            WorkflowTask.is_deleted.is_(False),
        )
    )


async def _finish_task(session, task) -> None:
    if task is None:
        return
    task.status = WorkflowTaskStatus.COMPLETED
    task.stage = "completed"
    task.finished_at = datetime.now(UTC)
    task.heartbeat_at = datetime.now(UTC)
    task.lease_owner = None
    task.lease_expires_at = None


def _remaining_seconds(deadline_at: datetime) -> float:
    remaining = (deadline_at - datetime.now(UTC)).total_seconds()
    if remaining <= 0:
        raise TimeoutError("solution deadline exceeded")
    return remaining


async def _require_current_profile(session, workspace_id, snapshot) -> None:
    if not snapshot.get("id") or snapshot.get("version") is None:
        return  # Historical runs predate the versioned snapshot contract.
    current = (
        await session.execute(
            select(CustomerProfile.status, CustomerProfile.version).where(
                CustomerProfile.id == uuid.UUID(snapshot["id"]),
                CustomerProfile.workspace_id == workspace_id,
                CustomerProfile.is_deleted.is_(False),
            )
        )
    ).one_or_none()
    if (
        current is None
        or current.status != ProfileStatus.CONFIRMED
        or current.version != snapshot["version"]
    ):
        raise AppError(
            ErrorCode.VALIDATION_FAILED, "客户画像已变化，请确认后重新创建方案", status_code=409
        )


def _validate_candidate(candidate) -> SolutionV2Payload:
    payload = SolutionV2Payload.model_validate(normalize_solution_v2_result(candidate))
    sections = payload.solution.model_dump()
    if not any(
        sections.get(name)
        for name in (
            "requirement_understanding",
            "initial_recommendations",
            "pending_confirmations",
        )
    ):
        raise ValueError("core solution sections must contain a requirement, recommendation or gap")
    evidence = {item.evidence_key: item for item in payload.evidence}
    for claim in payload.claims:
        if claim.verification_status != "entailed":
            continue
        if claim.boundary not in {"enterprise_capability", "historical_fact"}:
            continue
        for key in claim.evidence_refs:
            item = evidence[key]
            if (
                not (item.quote or "").strip()
                or not item.source_id.strip()
                or not item.source_version
            ):
                raise ValueError(
                    f"claim {claim.claim_id}: supporting evidence requires "
                    "quote, source and version"
                )
    return payload


def _classify_error(exc: Exception, stage: str) -> tuple[ErrorCode, bool]:
    if isinstance(exc, BudgetExceededError):
        return ErrorCode.TOKEN_BUDGET_EXCEEDED, False
    if isinstance(exc, AppError):
        return exc.code, exc.retryable
    if isinstance(exc, ValidationError | ValueError):
        return ErrorCode.AI_OUTPUT_INVALID, False
    if isinstance(exc, ModelClientError):
        return ErrorCode.MODEL_TEMPORARILY_UNAVAILABLE, exc.retryable
    if isinstance(exc, TimeoutError):
        return (
            ErrorCode.VERIFIER_UNAVAILABLE
            if stage in {"generating", "verifying"}
            else ErrorCode.MODEL_TEMPORARILY_UNAVAILABLE,
            True,
        )
    return ErrorCode.INTERNAL_ERROR, True


def _embedding_version(snapshot: dict) -> str | None:
    return next(
        (
            item.get("embedding_version")
            for item in [
                *snapshot.get("experiences", []),
                *snapshot.get("capabilities", []),
            ]
            if item.get("embedding_version")
        ),
        None,
    )


def _display_text(action: TrustAction) -> str:
    return {
        TrustAction.RELEASE: "快速方案已通过可信门禁，可按来源与边界使用。",
        TrustAction.DOWNGRADE: "快速方案已安全降级发布，高风险未核验内容已移除。",
        TrustAction.REVIEW: "快速方案已生成，但需要人工完成可信审核后才能正式使用。",
        TrustAction.BLOCK: "快速方案未通过可信门禁，已阻止正式发布。",
        TrustAction.PENDING: "快速方案正在执行可信检查。",
    }[action]
