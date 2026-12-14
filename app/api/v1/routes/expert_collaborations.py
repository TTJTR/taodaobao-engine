import hmac
import re
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, status

from app.api.deps import (
    AIEngineDependency,
    CurrentUser,
    DatabaseSession,
    FeishuAdapterDependency,
    WorkspaceId,
)
from app.core.config import settings
from app.core.errors import AppError, ErrorCode
from app.core.idempotency import IdempotencyRoute, require_idempotency_key
from app.core.responses import success_response
from app.db.database import get_session_factory
from app.db.repositories import ExpertCollaborationRepository
from app.integrations.feishu_events import (
    FeishuEventError,
    decode_event_body,
    parse_text_message_event,
    verify_event_signature,
)
from app.schemas.v1 import (
    AdoptExpertReplyRequest,
    CreateExpertCollaborationRequest,
    ExpertCollaborationRead,
    ExpertReplyEvent,
    ExpertReplyRead,
    UpdateExpertCollaborationRequest,
)
from app.services.expert_collaboration_service import (
    ExpertCollaborationService,
    resolve_collaboration_by_feishu_group,
    resolve_collaboration_workspace,
)

router = APIRouter(route_class=IdempotencyRoute)
events_router = APIRouter(route_class=IdempotencyRoute)


def serialize_collaboration(item) -> dict:
    return ExpertCollaborationRead.model_validate(item).model_dump(mode="json")


def _verify_feishu_token(payload: dict) -> None:
    if settings.feishu_mode != "live":
        return
    configured = settings.feishu_verification_token or ""
    supplied = str(payload.get("token") or (payload.get("header") or {}).get("token") or "")
    if not configured or not hmac.compare_digest(configured, supplied):
        raise AppError(ErrorCode.AUTH_REQUIRED, "飞书事件校验失败", status_code=401)


def _question_id_for_message(collaboration, text: str) -> str:
    questions = collaboration.questions or []
    ids = [str(q["question_id"]) for q in questions if q.get("question_id")]
    explicit = [
        qid for qid in ids
        if re.search(rf"(?<![a-z0-9_-]){re.escape(qid)}(?![a-z0-9_-])", text, re.I)
    ]
    if len(explicit) == 1:
        return explicit[0]
    if len(ids) == 1 and not re.search(r"(?:EXP-Q|GAP-)\d+", text, re.I):
        return ids[0]
    raise AppError(
        ErrorCode.VALIDATION_FAILED,
        "群内回复需包含问题编号，例如 EXP-Q1",
        status_code=422,
    )


@events_router.post("/events/feishu", status_code=status.HTTP_200_OK)
async def receive_native_feishu_event(
    request: Request,
) -> dict[str, object]:
    raw_body = await request.body()
    try:
        verify_event_signature(
            raw_body,
            timestamp=request.headers.get("X-Lark-Request-Timestamp"),
            nonce=request.headers.get("X-Lark-Request-Nonce"),
            signature=request.headers.get("X-Lark-Signature"),
            encrypt_key=settings.feishu_encrypt_key,
        )
        payload = decode_event_body(raw_body, settings.feishu_encrypt_key)
    except FeishuEventError as exc:
        raise AppError(ErrorCode.AUTH_REQUIRED, str(exc), status_code=401) from exc
    _verify_feishu_token(payload)
    if payload.get("type") == "url_verification":
        return {"challenge": str(payload.get("challenge") or "")}
    try:
        event = parse_text_message_event(payload)
    except FeishuEventError as exc:
        raise AppError(ErrorCode.VALIDATION_FAILED, "飞书消息格式无效", status_code=422) from exc
    if event is None:
        return {"code": 0}
    async with get_session_factory()() as session:
        collaboration, workspace_id, user_id = await resolve_collaboration_by_feishu_group(
            session, event["chat_id"], event.get("root_id")
        )
        candidate = next(
            (
                item
                for item in collaboration.candidate_records
                if item.get("feishu_user_id") == event["author_id"]
            ),
            None,
        )
        author_name = str((candidate or {}).get("display_name") or event["author_id"])
        reply, _ = await ExpertCollaborationService(
            session, workspace_id, user_id
        ).record_reply(
            collaboration_id=collaboration.id,
            question_id=_question_id_for_message(collaboration, event["text"]),
            author_id=event["author_id"],
            author_name=author_name,
            answer_text=event["text"],
            feishu_message_id=event["message_id"],
            message_url=f"feishu-message://{event['message_id']}",
        )
        reply_id = reply.id
    return {"code": 0, "data": {"reply_id": str(reply_id)}}


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_expert_collaboration(
    payload: CreateExpertCollaborationRequest,
    request: Request,
    session: DatabaseSession,
    current_user: CurrentUser,
    workspace_id: WorkspaceId,
    ai_engine: AIEngineDependency,
    feishu: FeishuAdapterDependency,
    _: str = Depends(require_idempotency_key),
) -> dict[str, object]:
    item = await ExpertCollaborationService(
        session, workspace_id, current_user.id, ai_engine, feishu
    ).create(payload.research_task_id)
    return success_response(request, serialize_collaboration(item))


@router.get("")
async def list_expert_collaborations(
    request: Request,
    session: DatabaseSession,
    current_user: CurrentUser,
    workspace_id: WorkspaceId,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> dict[str, object]:
    repository = ExpertCollaborationRepository(session, workspace_id)
    items = await repository.list_filtered(
        offset=(page - 1) * page_size, limit=page_size, user_id=current_user.id
    )
    total = await repository.count_filtered(user_id=current_user.id)
    return success_response(
        request,
        {
            "items": [serialize_collaboration(item) for item in items],
            "page": page,
            "page_size": page_size,
            "total": total,
            "has_more": page * page_size < total,
        },
    )


@router.get("/{collaboration_id}")
async def get_expert_collaboration(
    collaboration_id: uuid.UUID,
    request: Request,
    session: DatabaseSession,
    current_user: CurrentUser,
    workspace_id: WorkspaceId,
    ai_engine: AIEngineDependency,
    feishu: FeishuAdapterDependency,
) -> dict[str, object]:
    item = await ExpertCollaborationService(
        session, workspace_id, current_user.id, ai_engine, feishu
    ).get(collaboration_id)
    return success_response(request, serialize_collaboration(item))


@router.patch("/{collaboration_id}")
async def update_expert_collaboration(
    collaboration_id: uuid.UUID,
    payload: UpdateExpertCollaborationRequest,
    request: Request,
    session: DatabaseSession,
    current_user: CurrentUser,
    workspace_id: WorkspaceId,
    ai_engine: AIEngineDependency,
    feishu: FeishuAdapterDependency,
    _: str = Depends(require_idempotency_key),
) -> dict[str, object]:
    item = await ExpertCollaborationService(
        session, workspace_id, current_user.id, ai_engine, feishu
    ).update_draft(
        collaboration_id,
        group_name=payload.group_name,
        selected_expert_ids=payload.selected_expert_ids,
        questions=[question.model_dump(mode="json") for question in payload.questions],
    )
    return success_response(request, serialize_collaboration(item))


@router.post("/{collaboration_id}/confirm")
async def confirm_expert_collaboration(
    collaboration_id: uuid.UUID,
    request: Request,
    session: DatabaseSession,
    current_user: CurrentUser,
    workspace_id: WorkspaceId,
    ai_engine: AIEngineDependency,
    feishu: FeishuAdapterDependency,
    _: str = Depends(require_idempotency_key),
) -> dict[str, object]:
    item = await ExpertCollaborationService(
        session, workspace_id, current_user.id, ai_engine, feishu
    ).confirm(collaboration_id)
    return success_response(request, serialize_collaboration(item))


@events_router.post("/events/replies", status_code=status.HTTP_202_ACCEPTED)
async def receive_expert_reply(
    payload: ExpertReplyEvent,
    request: Request,
    session: DatabaseSession,
) -> dict[str, object]:
    if settings.feishu_mode == "live":
        configured = settings.feishu_verification_token or ""
        supplied = payload.verification_token or ""
        if not configured or not hmac.compare_digest(configured, supplied):
            raise AppError(ErrorCode.AUTH_REQUIRED, "飞书事件校验失败", status_code=401)
    workspace_id, user_id = await resolve_collaboration_workspace(session, payload.collaboration_id)
    reply, _ = await ExpertCollaborationService(
        session, workspace_id, user_id
    ).record_reply(
        collaboration_id=payload.collaboration_id,
        question_id=payload.question_id,
        author_id=payload.author_id,
        author_name=payload.author_name,
        answer_text=payload.answer_text,
        feishu_message_id=payload.feishu_message_id,
        message_url=payload.message_url,
    )
    return success_response(request, ExpertReplyRead.model_validate(reply).model_dump(mode="json"))


@router.post("/replies/{reply_id}/adopt")
async def adopt_expert_reply(
    reply_id: uuid.UUID,
    payload: AdoptExpertReplyRequest,
    request: Request,
    session: DatabaseSession,
    current_user: CurrentUser,
    workspace_id: WorkspaceId,
    ai_engine: AIEngineDependency,
    feishu: FeishuAdapterDependency,
    _: str = Depends(require_idempotency_key),
) -> dict[str, object]:
    reply = await ExpertCollaborationService(
        session, workspace_id, current_user.id, ai_engine, feishu
    ).adopt_reply(reply_id, payload.model_dump(mode="json"))
    return success_response(request, ExpertReplyRead.model_validate(reply).model_dump(mode="json"))
