import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.dialects import postgresql

from app.core.errors import AppError
from app.db.models import CollaborationStatus, ProcessStatus, ResearchTaskStatus
from app.services import research_pipeline
from app.services.expert_collaboration_service import ExpertCollaborationService
from app.services.research_service import ResearchTaskService


def research(status=ResearchTaskStatus.WAITING_EXPERT, audit=None):
    return SimpleNamespace(
        id=uuid.uuid4(), workspace_id=uuid.uuid4(), created_by_id=uuid.uuid4(),
        status=status, stage="waiting_expert", trace_id="test", audit=audit,
        knowledge_gaps=["Original data is unverified"], progress=85,
        evidence_snapshot={"experiences": []}, report=None,
    )


def test_skip_queues_once_and_leaves_the_evidence_gaps():
    task = research(audit={"passed": True})
    order = []
    session = SimpleNamespace(
        execute=AsyncMock(side_effect=lambda statement: order.append(statement)),
        commit=AsyncMock(side_effect=lambda: order.append("commit")),
        refresh=AsyncMock(),
    )
    service = ResearchTaskService(session, task.workspace_id, task.created_by_id)
    service._lock_task = AsyncMock()
    service.get = AsyncMock(return_value=task)
    assert asyncio.run(service.continue_without_expert(task.id)) is task
    assert asyncio.run(service.continue_without_expert(task.id)) is task
    assert task.status == ResearchTaskStatus.RESEARCHING
    assert task.audit == {"passed": True, "expert_review_status": "skipped"}
    assert task.knowledge_gaps == ["Original data is unverified"]
    assert len(order) == 2 and order[1] == "commit"
    statement = str(order[0].compile(dialect=postgresql.dialect()))
    assert "ON CONFLICT (kind, target_id) DO NOTHING" in statement


def test_skip_cannot_restart_a_cancelled_task():
    task = research(ResearchTaskStatus.CANCELLED)
    session = SimpleNamespace(execute=AsyncMock(), commit=AsyncMock())
    service = ResearchTaskService(session, task.workspace_id, task.created_by_id)
    service._lock_task = AsyncMock()
    service.get = AsyncMock(return_value=task)
    with pytest.raises(AppError) as failure:
        asyncio.run(service.continue_without_expert(task.id))
    assert failure.value.status_code == 409
    session.commit.assert_not_awaited()


@pytest.mark.parametrize("skip", [False, True])
def test_reply_is_recorded_once_and_only_first_waiting_reply_can_enqueue(skip):
    task = research(
        ResearchTaskStatus.RESEARCHING if skip else ResearchTaskStatus.WAITING_EXPERT,
        {"expert_review_status": "skipped"} if skip else None,
    )
    if skip:
        task.stage = "expert_review_skipped"
    group = SimpleNamespace(
        id=uuid.uuid4(), research_task_id=task.id, status=CollaborationStatus.SENT,
        questions=[{"question_id": "EXP-Q1"}],
        candidate_records=[{"candidate_id": "expert", "feishu_user_id": "feishu-expert"}],
        selected_expert_ids=["expert"],
    )
    reply = SimpleNamespace(collaboration_id=group.id)
    session = SimpleNamespace(execute=AsyncMock(), commit=AsyncMock(), refresh=AsyncMock())
    service = ExpertCollaborationService(session, task.workspace_id, task.created_by_id)
    service.get = AsyncMock(return_value=group)
    service.tasks.get = AsyncMock(return_value=task)
    service.replies.get_by_message_id = AsyncMock(side_effect=[None, reply])
    service.replies.create = AsyncMock(return_value=reply)
    event = {
        "collaboration_id": group.id, "question_id": "EXP-Q1", "author_id": "feishu-expert",
        "author_name": "Expert", "answer_text": "New evidence",
        "feishu_message_id": "message-1", "message_url": "feishu-message://message-1",
    }
    statements = []
    with (
        patch("app.services.expert_collaboration_service.lock_research_task", new=AsyncMock()),
        patch.object(session, "execute", new=AsyncMock(side_effect=statements.append)),
    ):
        assert asyncio.run(service.record_reply(**event))[0] is reply
        assert asyncio.run(service.record_reply(**event))[0] is reply
    service.replies.create.assert_awaited_once()
    if skip:
        assert statements == []
        assert task.stage == "expert_review_skipped"
    else:
        assert statements
        for statement in statements:
            sql = str(statement.compile(dialect=postgresql.dialect()))
            assert "ON CONFLICT (kind, target_id) DO NOTHING" in sql
        assert task.stage == "expert_feedback_received"


def test_pipeline_goes_from_skipped_review_to_completed_report():
    task = research(ResearchTaskStatus.RESEARCHING, {"expert_review_status": "skipped"})
    session = AsyncMock()
    session.__aenter__.return_value = session
    finished = [
        SimpleNamespace(stage=name, status=ProcessStatus.COMPLETED)
        for name in research_pipeline.RESEARCH_STAGES if name != "final_report"
    ]
    rows = SimpleNamespace(list_for_task=AsyncMock(return_value=finished))

    async def generate(_, selected, _rows, stage, _engine, expert_answers):
        assert stage == "final_report" and expert_answers == []
        selected.report = {"summary": "Evidence based report"}
        return {"status": "completed"}

    stage = AsyncMock(side_effect=generate)
    with (
        patch.object(research_pipeline, "get_session_factory", return_value=lambda: session),
        patch.object(
            research_pipeline, "ResearchTaskRepository",
            return_value=SimpleNamespace(get=AsyncMock(return_value=task)),
        ),
        patch.object(research_pipeline, "ResearchStepRepository", return_value=rows),
        patch.object(research_pipeline, "lock_research_task", new=AsyncMock()),
        patch.object(research_pipeline, "_run_stage", new=stage),
    ):
        asyncio.run(research_pipeline.run_research_pipeline(
            task.id, task.workspace_id, task.created_by_id, None,
        ))
    stage.assert_awaited_once()
    assert task.status == ResearchTaskStatus.COMPLETED and task.progress == 100
    assert task.report == {"summary": "Evidence based report"}


def test_worker_claimed_resume_finalizes_completed_research():
    from datetime import UTC, datetime, timedelta

    from app.db.models import WorkflowTaskStatus
    from app.services import durable_worker

    task = research(ResearchTaskStatus.RESEARCHING, {"expert_review_status": "skipped"})
    work = SimpleNamespace(
        id=uuid.uuid4(), kind="research_resume", workspace_id=task.workspace_id,
        target_id=task.id, status=WorkflowTaskStatus.RUNNING, lease_owner="worker",
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=6),
    )
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.get.return_value = work
    session.scalar.return_value = work

    async def finish(research_id, workspace_id, user_id, _ai):
        assert (research_id, workspace_id, user_id) == (
            task.id, task.workspace_id, task.created_by_id
        )
        task.status = ResearchTaskStatus.COMPLETED

    with (
        patch.object(durable_worker, "get_session_factory", return_value=lambda: session),
        patch.object(durable_worker, "lock_research_task", new=AsyncMock()),
        patch.object(durable_worker, "workspace_ai_engine", new=AsyncMock()),
        patch.object(
            durable_worker, "ResearchTaskRepository",
            return_value=SimpleNamespace(get=AsyncMock(return_value=task)),
        ),
        patch.object(durable_worker, "run_research_pipeline", new=AsyncMock(side_effect=finish)),
    ):
        asyncio.run(durable_worker.process_claimed_task(
            work.id, work.workspace_id, work.kind, work.target_id,
        ))
    assert work.status == WorkflowTaskStatus.COMPLETED
    assert work.lease_owner is None and work.lease_expires_at is None
    session.commit.assert_awaited_once()


def test_existing_waiting_reply_recovers_missing_workflow():
    from app.services import durable_worker

    task = research()
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.execute.return_value = SimpleNamespace(
        all=lambda: [(task.id, task.workspace_id)]
    )
    session.scalar.return_value = task
    with (
        patch.object(durable_worker, "get_session_factory", return_value=lambda: session),
        patch.object(durable_worker, "lock_research_task", new=AsyncMock()),
        patch.object(durable_worker, "enqueue_research_resume", new=AsyncMock()) as enqueue,
    ):
        asyncio.run(durable_worker.recover_unqueued_expert_resumes())
    enqueue.assert_awaited_once_with(session, task)
    session.commit.assert_awaited_once()
    sql = str(session.scalar.await_args.args[0].compile(dialect=postgresql.dialect()))
    assert "expert_replies" in sql and "NOT (EXISTS" in sql and "workflow_tasks" in sql
    assert task.status == ResearchTaskStatus.RESEARCHING
    assert task.stage == "expert_feedback_received"


def test_reply_is_used_before_final_report_generation():
    task = research(ResearchTaskStatus.RESEARCHING)
    task.stage = "expert_feedback_received"
    session = AsyncMock()
    session.__aenter__.return_value = session
    checkpoints = [
        SimpleNamespace(stage=name, status=ProcessStatus.COMPLETED)
        for name in research_pipeline.RESEARCH_STAGES if name != "final_report"
    ]
    steps = SimpleNamespace(list_for_task=AsyncMock(return_value=checkpoints))
    stage_calls = []
    answer = {"answer_text": "Expert confirmed the pilot", "boundary": "pending_confirmation"}

    async def run_stage(_, selected, _steps, stage, _engine, answers):
        stage_calls.append(stage)
        if stage == "awaiting_expert":
            assert answers == [answer]
            selected.findings = answers
        if stage == "final_report":
            assert selected.findings == [answer]
            selected.report = {"summary": answer["answer_text"]}
        return {"status": "completed"}

    with (
        patch.object(research_pipeline, "get_session_factory", return_value=lambda: session),
        patch.object(
            research_pipeline, "ResearchTaskRepository",
            return_value=SimpleNamespace(get=AsyncMock(return_value=task)),
        ),
        patch.object(research_pipeline, "ResearchStepRepository", return_value=steps),
        patch.object(
            research_pipeline, "ResearchTaskService",
            return_value=SimpleNamespace(expert_answers=AsyncMock(return_value=[answer])),
        ),
        patch.object(research_pipeline, "lock_research_task", new=AsyncMock()),
        patch.object(research_pipeline, "_run_stage", side_effect=run_stage),
    ):
        asyncio.run(research_pipeline.run_research_pipeline(
            task.id, task.workspace_id, task.created_by_id, None,
        ))
    assert stage_calls == ["awaiting_expert", "final_report"]
    assert task.status == ResearchTaskStatus.COMPLETED
