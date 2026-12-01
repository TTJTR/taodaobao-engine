import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, select

from app.core.errors import AppError
from app.db.models import (
    ExpertCollaboration,
    Presentation,
    ProfileStatus,
    RehearsalSession,
    ResearchTask,
    Session,
    SolutionRun,
)
from app.db.repositories.conversation_access import conversation_access_filters
from app.services.research_service import ResearchTaskService
from app.services.runtime_service import RuntimeService
from app.services.session_service import SessionService

WORKSPACE, OTHER_WORKSPACE, USER_A, USER_B = (uuid.uuid4() for _ in range(4))
PERSONAL = {
    Session: ("created_by_id",),
    ResearchTask: ("created_by_id",),
    SolutionRun: ("session_id",),
    Presentation: ("solution_run_id", "research_task_id"),
    ExpertCollaboration: ("research_task_id",),
    RehearsalSession: ("created_by_id", "solution_run_id", "research_task_id"),
}


@pytest.fixture
def rows():
    engine = create_engine("sqlite://")
    with engine.connect() as db:
        def insert(model, workspace=WORKSPACE, deleted=False, **related):
            identifier = uuid.uuid4()
            values = (identifier, workspace, deleted, *(
                related.get(column) for column in PERSONAL[model]
            ))
            values = tuple(item.hex if isinstance(item, uuid.UUID) else item for item in values)
            places = ",".join("?" for _ in values)
            db.exec_driver_sql(f"INSERT INTO {model.__tablename__} VALUES ({places})", values)
            return identifier

        for model, columns in PERSONAL.items():
            related = "".join(f", {column} TEXT" for column in columns)
            db.exec_driver_sql(
                f"CREATE TABLE {model.__tablename__} "
                f"(id TEXT, workspace_id TEXT, is_deleted BOOLEAN{related})"
            )
        session_a = insert(Session, created_by_id=USER_A)
        session_b = insert(Session, created_by_id=USER_B)
        deleted = insert(Session, created_by_id=USER_A, deleted=True)
        foreign = insert(Session, workspace=OTHER_WORKSPACE, created_by_id=USER_A)
        research_a = insert(ResearchTask, created_by_id=USER_A)
        research_b = insert(ResearchTask, created_by_id=USER_B)
        solution_a = insert(SolutionRun, session_id=session_a)
        solution_b = insert(SolutionRun, session_id=session_b)
        insert(SolutionRun, session_id=deleted)
        insert(SolutionRun, session_id=foreign)
        presentation_a = insert(Presentation, solution_run_id=solution_a)
        presentation_b = insert(Presentation, research_task_id=research_b)
        collaboration_a = insert(ExpertCollaboration, research_task_id=research_a)
        collaboration_b = insert(ExpertCollaboration, research_task_id=research_b)
        rehearsal_a = insert(RehearsalSession, created_by_id=USER_A, solution_run_id=solution_a)
        rehearsal_b = insert(RehearsalSession, created_by_id=USER_B)
        insert(RehearsalSession, created_by_id=USER_A, research_task_id=research_b)
        yield db, {
            Session: (session_a, session_b),
            ResearchTask: (research_a, research_b),
            SolutionRun: (solution_a, solution_b),
            Presentation: (presentation_a, presentation_b),
            ExpertCollaboration: (collaboration_a, collaboration_b),
            RehearsalSession: (rehearsal_a, rehearsal_b),
        }
    engine.dispose()


@pytest.mark.parametrize("model", tuple(PERSONAL))
def test_private_queries_return_only_owned_records(rows, model):
    db, ids = rows
    for user, expected in zip((USER_A, USER_B), ids[model], strict=True):
        base = (model.workspace_id == WORKSPACE, model.is_deleted.is_(False))
        filters = conversation_access_filters(model, WORKSPACE, user)
        assert db.scalars(select(model.id).where(*base, *filters)).all() == [expected]
        if model is not ExpertCollaboration:
            runtime_filters = RuntimeService(None, WORKSPACE, user)._filters(model)
            assert db.scalars(select(model.id).where(*runtime_filters)).all() == [expected]


def test_session_owner_can_read_but_other_user_cannot_load_or_append():
    session_id = uuid.uuid4()
    shared_profile_id = uuid.uuid4()
    chat = SimpleNamespace(
        id=session_id, created_by_id=USER_A, customer_profile_id=shared_profile_id
    )
    for user in (USER_A, USER_B):
        service = SessionService(None, WORKSPACE, user)
        service.sessions.get = AsyncMock(return_value=chat)
        service.messages.list_for_session = AsyncMock(return_value=["owner-message"])
        if user == USER_A:
            assert asyncio.run(service.get_detail(session_id)) == (chat, ["owner-message"])
        else:
            with pytest.raises(AppError) as blocked:
                asyncio.run(service.get_detail(session_id))
            assert blocked.value.status_code == 404
            service.messages.list_for_session.assert_not_awaited()
            with pytest.raises(AppError) as blocked:
                asyncio.run(service.create_turn(session_id, "blocked"))
            assert blocked.value.status_code == 404


def test_other_user_cannot_create_research_from_someone_elses_session():
    service = ResearchTaskService(None, WORKSPACE, USER_B)
    profile_id = uuid.uuid4()
    service.profiles.get = AsyncMock(
        return_value=SimpleNamespace(id=profile_id, status=ProfileStatus.CONFIRMED)
    )
    service.sessions.get = AsyncMock(
        return_value=SimpleNamespace(customer_profile_id=profile_id, created_by_id=USER_A)
    )
    service.messages.list_for_session = AsyncMock()
    with pytest.raises(AppError) as blocked:
        asyncio.run(service.create(
            customer_profile_id=profile_id, session_id=uuid.uuid4(), title=None,
            question="blocked", completion_conditions=[],
        ))
    assert blocked.value.status_code == 404
    service.messages.list_for_session.assert_not_awaited()

def test_expert_create_checks_owner_before_returning_existing_collaboration():
    from unittest.mock import patch

    from app.services.expert_collaboration_service import ExpertCollaborationService

    service = ExpertCollaborationService(None, WORKSPACE, USER_B, None, None)
    service.collaborations.get_active_for_task = AsyncMock(return_value=SimpleNamespace())
    service._lock_task = AsyncMock()
    with patch(
        "app.services.research_service.ResearchTaskRepository.get",
        new=AsyncMock(return_value=SimpleNamespace(created_by_id=USER_A)),
    ):
        with pytest.raises(AppError) as blocked:
            asyncio.run(service.create(uuid.uuid4()))
    assert blocked.value.status_code == 404
    service._lock_task.assert_not_awaited()
    service.collaborations.get_active_for_task.assert_not_awaited()
