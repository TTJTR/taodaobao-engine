from sqlalchemy import or_, select

from app.db.models import (
    ExpertCollaboration,
    Presentation,
    RehearsalSession,
    ResearchTask,
    Session,
    SolutionRun,
)


def _owned(model, workspace_id, user_id):
    return (
        model.workspace_id == workspace_id,
        model.created_by_id == user_id,
        model.is_deleted.is_(False),
    )


def _owns_object(model, object_id, workspace_id, user_id):
    return (
        select(model.id)
        .where(model.id == object_id, *_owned(model, workspace_id, user_id))
        .correlate_except(model)
        .exists()
    )


def _owns_solution(run_id, workspace_id, user_id):
    return (
        select(SolutionRun.id)
        .where(
            SolutionRun.id == run_id,
            SolutionRun.workspace_id == workspace_id,
            SolutionRun.is_deleted.is_(False),
            _owns_object(Session, SolutionRun.session_id, workspace_id, user_id),
        )
        .correlate_except(SolutionRun)
        .exists()
    )


def conversation_access_filters(model, workspace_id, user_id):
    if model in (Session, ResearchTask):
        return _owned(model, workspace_id, user_id)
    if model is SolutionRun:
        return (_owns_object(Session, model.session_id, workspace_id, user_id),)
    if model is ExpertCollaboration:
        return (_owns_object(ResearchTask, model.research_task_id, workspace_id, user_id),)
    if model is Presentation:
        return (
            or_(
                _owns_solution(model.solution_run_id, workspace_id, user_id),
                _owns_object(ResearchTask, model.research_task_id, workspace_id, user_id),
            ),
        )
    if model is RehearsalSession:
        return (
            model.created_by_id == user_id,
            or_(
                model.solution_run_id.is_(None),
                _owns_solution(model.solution_run_id, workspace_id, user_id),
            ),
            or_(
                model.research_task_id.is_(None),
                _owns_object(ResearchTask, model.research_task_id, workspace_id, user_id),
            ),
        )
    return ()
