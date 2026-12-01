import asyncio
import os
import uuid
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.deps import get_current_user, get_db, get_workspace_rehearsal_ai_workflow
from app.db.models import (
    CustomerProfile,
    ProfileStatus,
    RehearsalSession,
    RehearsalStatus,
    RehearsalTurn,
    Session,
    User,
)
from app.main import app

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"), reason="disposable PostgreSQL required"
)


@pytest_asyncio.fixture
async def sample(monkeypatch):
    engine = create_async_engine(os.environ["TEST_DATABASE_URL"])
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def test_session():
        async with factory() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, test_session)
    workspace = uuid.uuid4()
    async with factory() as db:
        a = User(workspace_id=workspace, feishu_user_id="a", name="Synthetic A")
        b = User(workspace_id=workspace, feishu_user_id="b", name="Synthetic B")
        p = CustomerProfile(
            workspace_id=workspace,
            customer_name="Synthetic regression sample",
            profile={},
            status=ProfileStatus.CONFIRMED,
        )
        db.add_all([a, b, p])
        await db.flush()
        quick = Session(
            workspace_id=workspace,
            customer_profile_id=p.id,
            created_by_id=a.id,
            title="Private synthetic chat",
        )
        rehearsal = RehearsalSession(
            workspace_id=workspace,
            customer_profile_id=p.id,
            created_by_id=a.id,
            title="Concurrent turns",
            role="customer",
            difficulty="normal",
            max_turns=3,
            status=RehearsalStatus.RUNNING,
            trace_id=uuid.uuid4().hex,
            current_turn=1,
            context_snapshot={"rehearsal_persona": {}},
        )
        db.add_all([quick, rehearsal])
        await db.flush()
        db.add(
            RehearsalTurn(
                workspace_id=workspace,
                rehearsal_id=rehearsal.id,
                sequence=1,
                customer_question="What is the first step?",
            )
        )
        await db.commit()
        yield SimpleNamespace(
            a=SimpleNamespace(id=a.id, workspace_id=workspace, feishu_user_id="a"),
            b=SimpleNamespace(id=b.id, workspace_id=workspace, feishu_user_id="b"),
            quick=quick.id,
            rehearsal=rehearsal.id,
        )
    await engine.dispose()


@pytest.mark.asyncio
async def test_quick_solution_is_private_within_shared_workspace(sample, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: sample.b)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        detail = await c.get(f"/api/v1/sessions/{sample.quick}")
        assert detail.status_code in (403, 404), (
            f"Owner B can read A's quick-session detail: HTTP {detail.status_code}"
        )


@pytest.mark.asyncio
async def test_parallel_rehearsal_answers_return_no_5xx(sample, monkeypatch):
    class AI:
        entered = 0

        async def evaluate_answer(self, *args, **kwargs):
            self.entered += 1
            await asyncio.sleep(0.5)
            return {"score": 1}

        async def generate_question(self, *args, **kwargs):
            return "Follow-up question", {}

    ai = AI()
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: sample.a)
    monkeypatch.setitem(app.dependency_overrides, get_workspace_rehearsal_ai_workflow, lambda: ai)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as c:

        async def send(answer):
            return await c.post(
                f"/api/v1/rehearsals/{sample.rehearsal}/turns",
                json={"answer": answer, "expected_sequence": 1},
                headers={"Idempotency-Key": uuid.uuid4().hex},
            )

        replies = await asyncio.gather(
            send("First synthetic answer"), send("Second synthetic answer")
        )
        codes = [r.status_code for r in replies]
        assert ai.entered == 1
        assert sorted(codes) == [200, 409]


@pytest.mark.asyncio
async def test_delete_hides_owned_session_and_allows_unused_profile_removal(sample, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: sample.b)
    engine = create_async_engine(os.environ["TEST_DATABASE_URL"])
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        profile_id = (await db.get(Session, sample.quick)).customer_profile_id
    await engine.dispose()

    def headers():
        return {"Idempotency-Key": uuid.uuid4().hex}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        chat_url = f"/api/v1/sessions/{sample.quick}"
        profile_url = f"/api/v1/customer-profiles/{profile_id}"
        assert (await c.delete(chat_url, headers=headers())).status_code == 404
        monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: sample.a)
        assert (await c.delete(profile_url, headers=headers())).status_code == 409
        assert (await c.delete(chat_url, headers=headers())).status_code == 200
        assert (await c.get(chat_url)).status_code == 404
        assert (await c.delete(profile_url, headers=headers())).status_code == 200
        assert (await c.get(profile_url)).status_code == 404
        restored = await c.post(
            "/api/v1/customer-profiles",
            headers=headers(),
            json={"customer_name": "Synthetic regression sample"},
        )
        assert restored.status_code == 201


@pytest.mark.asyncio
async def test_expert_reply_has_durable_resume_after_commit(sample):
    from sqlalchemy import select

    from app.ai import MockAIEngine
    from app.db.models import (
        CollaborationStatus,
        ExpertCollaboration,
        ExpertReply,
        ResearchTask,
        ResearchTaskStatus,
        WorkflowTask,
    )
    from app.integrations import MockFeishuAdapter
    from app.services.expert_collaboration_service import ExpertCollaborationService

    engine = create_async_engine(os.environ["TEST_DATABASE_URL"])
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as db:
            quick = await db.get(Session, sample.quick)
            research = ResearchTask(
                workspace_id=sample.a.workspace_id,
                customer_profile_id=quick.customer_profile_id,
                created_by_id=sample.a.id,
                title="Synthetic research",
                question="How should we validate this?",
                status=ResearchTaskStatus.WAITING_EXPERT,
                stage="waiting_expert",
                trace_id=uuid.uuid4().hex,
                profile_snapshot={},
            )
            db.add(research)
            await db.flush()
            collab = ExpertCollaboration(
                workspace_id=sample.a.workspace_id,
                research_task_id=research.id,
                created_by_id=sample.a.id,
                group_name="Synthetic expert review",
                status=CollaborationStatus.SENT,
                context_snapshot={},
                questions=[{"question_id": "q1"}],
                candidate_records=[{"candidate_id": "c1", "feishu_user_id": "expert"}],
                selected_expert_ids=["c1"],
            )
            db.add(collab)
            await db.commit()
            rid = research.id
            cid = collab.id
            message = uuid.uuid4().hex
            data = dict(
                collaboration_id=cid,
                question_id="q1",
                author_id="expert",
                author_name="Synthetic expert",
                answer_text="Measure the baseline first.",
                feishu_message_id=message,
                message_url="https://example.invalid/message",
            )
            service = ExpertCollaborationService(
                db,
                sample.a.workspace_id,
                sample.a.id,
                MockAIEngine(),
                MockFeishuAdapter("http://127.0.0.1:8000"),
            )
            await service.record_reply(**data)

        # A new database session represents recovery after the handler process exits.
        async with factory() as db:
            reply = await db.scalar(
                select(ExpertReply).where(ExpertReply.feishu_message_id == message)
            )
            research = await db.get(ResearchTask, rid)
            tasks = list(
                (await db.scalars(select(WorkflowTask).where(WorkflowTask.target_id == rid))).all()
            )
            assert reply is not None
            assert len(tasks) == 1, (
                f"Stage {research.stage} persisted with {len(tasks)} resume tasks"
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_research_delete_requires_owner_and_a_terminal_state(sample, monkeypatch):
    from app.db.models import ResearchTask, ResearchTaskStatus

    engine = create_async_engine(os.environ["TEST_DATABASE_URL"])
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as db:
            chat = await db.get(Session, sample.quick)
            task = ResearchTask(
                workspace_id=sample.a.workspace_id,
                customer_profile_id=chat.customer_profile_id,
                created_by_id=sample.a.id,
                title="Synthetic research to delete",
                question="What should be verified?",
                status=ResearchTaskStatus.WAITING_EXPERT,
                stage="waiting_expert",
                trace_id=uuid.uuid4().hex,
                profile_snapshot={},
            )
            db.add(task)
            await db.commit()
            task_id = task.id
    finally:
        await engine.dispose()

    def headers():
        return {"Idempotency-Key": uuid.uuid4().hex}

    url = f"/api/v1/research-tasks/{task_id}"
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: sample.b)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        assert (await c.delete(url, headers=headers())).status_code == 404
        monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: sample.a)
        assert (await c.delete(url, headers=headers())).status_code == 409
        cancelled = await c.post(f"{url}/cancel", headers=headers(), json={"reason": "test"})
        assert cancelled.status_code == 200
        assert (await c.delete(url, headers=headers())).status_code == 200
        assert (await c.get(url)).status_code == 404
