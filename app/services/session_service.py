import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_embedding_provider
from app.core.config import settings
from app.core.errors import AppError, ErrorCode
from app.db.models import (
    Message,
    MessageRole,
    ProcessStatus,
    ProfileStatus,
    Session,
    SolutionRun,
    WorkflowTask,
    WorkflowTaskStatus,
)
from app.db.repositories import (
    CustomerProfileRepository,
    MessageRepository,
    SessionRepository,
    SolutionRunRepository,
)
from app.services.external_context_service import ExternalContextService
from app.services.retrieval_service import RetrievalService


class SessionService:
    def __init__(self, session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID) -> None:
        self.session = session
        self.workspace_id = workspace_id
        self.user_id = user_id
        self.sessions = SessionRepository(session, workspace_id)
        self.messages = MessageRepository(session, workspace_id)
        self.runs = SolutionRunRepository(session, workspace_id)
        self.profiles = CustomerProfileRepository(session, workspace_id)

    async def create(self, customer_profile_id: uuid.UUID, title: str | None) -> Session:
        profile = await self.profiles.get(customer_profile_id)
        if profile is None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "客户画像不存在", status_code=404)
        chat = await self.sessions.create(
            customer_profile_id=customer_profile_id,
            created_by_id=self.user_id,
            title=(title or "新方案会话").strip() or "新方案会话",
        )
        await self.session.commit()
        await self.session.refresh(chat)
        return chat

    async def get(self, session_id: uuid.UUID) -> Session:
        chat = await self.sessions.get(session_id)
        if chat is None or chat.created_by_id != self.user_id:
            raise AppError(ErrorCode.VALIDATION_FAILED, "会话不存在", status_code=404)
        return chat

    async def get_detail(self, session_id: uuid.UUID) -> tuple[Session, list[Message]]:
        chat = await self.get(session_id)
        return chat, await self.messages.list_for_session(session_id)

    async def list_sessions(
        self,
        *,
        page: int,
        page_size: int,
        profile_id: uuid.UUID | None,
    ) -> tuple[list[Session], int]:
        items = await self.sessions.list_filtered(
            offset=(page - 1) * page_size,
            limit=page_size,
            user_id=self.user_id,
            profile_id=profile_id,
        )
        total = await self.sessions.count_filtered(user_id=self.user_id, profile_id=profile_id)
        return items, total

    async def delete(self, session_id: uuid.UUID) -> None:
        await self.get(session_id)
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"{self.workspace_id}:session-sequence:{session_id}"},
        )
        chat = await self.get(session_id)
        active = await self.session.scalar(
            select(SolutionRun.id).where(
                SolutionRun.workspace_id == self.workspace_id,
                SolutionRun.session_id == session_id,
                SolutionRun.is_deleted.is_(False),
                SolutionRun.status.in_((ProcessStatus.PENDING, ProcessStatus.RUNNING)),
            ).limit(1)
        )
        if active is not None:
            raise AppError(
                ErrorCode.VALIDATION_FAILED, "会话正在生成方案，请等待完成后再删除", status_code=409
            )
        await self.sessions.soft_delete(chat)
        await self.session.commit()

    async def explore(self, session_id: uuid.UUID, content: str) -> dict:
        chat = await self.get(session_id)
        profile = await self.profiles.get(chat.customer_profile_id)
        if profile is None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "客户画像不存在", status_code=404)
        query = content.strip()
        if not query:
            raise AppError(ErrorCode.VALIDATION_FAILED, "请输入探索需求", status_code=422)
        try:
            provider = get_embedding_provider()
        except AppError as exc:
            if exc.code != ErrorCode.PROVIDER_UNAVAILABLE:
                raise
            provider = None
        snapshot = await RetrievalService(self.session, self.workspace_id).retrieve(
            query, embedding_provider=provider
        )
        cases = snapshot["experiences"]
        fields = {
            "goals": "客户希望通过本项目实现什么可衡量的目标？",
            "constraints": "预算、上线时间和部署环境有哪些限制？",
            "existing_systems": "需要对接哪些现有系统？",
        }
        profile_data = profile.profile or {}
        questions = [question for field, question in fields.items() if not profile_data.get(field)]
        if not questions:
            questions = ["本次需求有哪些必须满足的验收指标？"]
        case_names = [
            item.get("source_title") or item["data"].get("name") or item["id"]
            for item in cases
        ]
        result_text = "\n".join([
            "需求探索",
            "候选案例：" + ("、".join(case_names) or "没有找到可展示的案例"),
            "建议追问",
            *(f"· {question}" for question in questions),
        ])
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"{self.workspace_id}:session-sequence:{session_id}"},
        )
        await self.get(session_id)
        sequence = await self.messages.next_sequence(session_id)
        for offset, (role, body) in enumerate(
            [(MessageRole.USER, query), (MessageRole.ASSISTANT, result_text)]
        ):
            await self.messages.create(
                session_id=session_id,
                solution_run_id=None,
                role=role,
                content=body,
                sequence=sequence + offset,
            )
        chat.updated_at = datetime.now(UTC)
        await self.session.commit()
        return {"mode": "explore", "cases": cases, "questions": questions}

    async def create_turn(
        self,
        session_id: uuid.UUID,
        content: str,
        *,
        intelligence_snapshot_id: uuid.UUID | None = None,
        response_matrix_id: uuid.UUID | None = None,
    ) -> tuple[Message, SolutionRun]:
        chat = await self.get(session_id)
        profile = await self.profiles.get(chat.customer_profile_id)
        if profile is None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "客户画像不存在", status_code=404)
        if profile.status != ProfileStatus.CONFIRMED:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "快速方案只能使用已确认客户画像",
                status_code=409,
            )
        external_context = await ExternalContextService(self.session, self.workspace_id).freeze(
            profile_id=profile.id,
            intelligence_snapshot_id=intelligence_snapshot_id,
            response_matrix_id=response_matrix_id,
        )
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"{self.workspace_id}:session-sequence:{session_id}"},
        )
        await self.get(session_id)
        message = await self.messages.create(
            session_id=session_id,
            solution_run_id=None,
            role=MessageRole.USER,
            content=content.strip(),
            sequence=await self.messages.next_sequence(session_id),
        )
        run = await self.runs.create(
            session_id=session_id,
            request_message_id=message.id,
            intelligence_snapshot_id=intelligence_snapshot_id,
            profile_snapshot={
                "id": str(profile.id),
                "customer_name": profile.customer_name,
                "profile": profile.profile,
                "status": profile.status.value,
                "version": getattr(profile, "version", None),
            },
            retrieval_snapshot={"external_context": external_context} if external_context else None,
            status=ProcessStatus.PENDING,
            retryable=False,
            stage="queued",
            deadline_at=datetime.now(UTC) + timedelta(seconds=settings.solution_deadline_seconds),
        )
        self.session.add(
            WorkflowTask(
                workspace_id=self.workspace_id,
                kind="solution_run",
                target_id=run.id,
                status=WorkflowTaskStatus.QUEUED,
                stage="queued",
                trace_id=run.trace_id,
                payload={},
                attempt_count=0,
                max_attempts=3,
                available_at=datetime.now(UTC),
                deadline_at=run.deadline_at,
            )
        )
        chat.updated_at = datetime.now(UTC)
        await self.session.commit()
        await self.session.refresh(message)
        await self.session.refresh(run)
        return message, run
