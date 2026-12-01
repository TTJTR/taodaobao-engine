import hashlib
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.ai import MockAIEngine
from app.db.models import (
    Capability,
    Experience,
    Job,
    JobType,
    ProcessStatus,
    ReviewStatus,
    Source,
    SourceFreshness,
    SourcePurpose,
    SourceStatus,
    SourceType,
    User,
    WorkflowTask,
)
from app.integrations import MockFeishuAdapter
from app.services import job_runner as runner_module
from app.services.retrieval_service import RetrievalService
from app.services.source_service import SOURCE_JOB_TIMEOUT_SECONDS, SourceService

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")


@pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL is not configured")
@pytest.mark.asyncio
async def test_experience_and_capability_sources_create_separate_review_drafts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(TEST_DATABASE_URL, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr(runner_module, "get_session_factory", lambda: factory)
    workspace_id = uuid.uuid4()
    user_id = uuid.uuid4()
    conclusion = "最后一轮验收确认告警延迟低于 3 分钟"

    async with engine.begin() as connection:
        await connection.execute(text("TRUNCATE TABLE users CASCADE"))

    async with factory() as session:
        session.add(
            User(
                id=user_id,
                workspace_id=workspace_id,
                feishu_user_id="source-flow-user",
                name="资料贡献者",
            )
        )
        await session.flush()
        sources = [
            Source(
                workspace_id=workspace_id,
                imported_by_id=user_id,
                type=SourceType.PASTED_TEXT,
                purpose=SourcePurpose.EXPERIENCE,
                title="项目复盘",
                content="# 背景\n" + "试点由人工复核。\n" * 270 + "\n# 验收结果\n" + conclusion,
                tags=[],
                status=SourceStatus.PENDING,
            ),
            Source(
                workspace_id=workspace_id,
                imported_by_id=user_id,
                type=SourceType.PASTED_TEXT,
                purpose=SourcePurpose.CAPABILITY,
                title="产品 PRD",
                content="系统支持旁路接入，输入为业务事件，输出为分析结果。",
                tags=[],
                status=SourceStatus.PENDING,
            ),
        ]
        session.add_all(sources)
        await session.flush()
        jobs = [
            Job(
                workspace_id=workspace_id,
                type=JobType.SOURCE_PROCESSING,
                target_id=source.id,
                status=ProcessStatus.PENDING,
                stage="pending",
                retry_count=0,
            )
            for source in sources
        ]
        session.add_all(jobs)
        await session.commit()

    adapter = MockFeishuAdapter("http://127.0.0.1:8000")
    ai_engine = MockAIEngine()
    original_extract = ai_engine.extract_experience
    chunks_seen = []

    async def extract_chunk(content, source_id):
        chunks_seen.append(content)
        draft = await original_extract(content, source_id)
        if conclusion in content:
            draft.update(result=conclusion, source_quote=conclusion)
        return draft

    monkeypatch.setattr(ai_engine, "extract_experience", extract_chunk)
    for source, job in zip(sources, jobs, strict=True):
        await runner_module.run_source_job(
            job.id, source.id, workspace_id, adapter, ai_engine
        )

    async with factory() as session:
        experience = await session.scalar(
            select(Experience).where(Experience.workspace_id == workspace_id)
        )
        capability = await session.scalar(
            select(Capability).where(Capability.workspace_id == workspace_id)
        )
        refreshed_sources = list(
            await session.scalars(
                select(Source)
                .where(Source.workspace_id == workspace_id)
                .order_by(Source.created_at)
            )
        )

        assert experience is not None
        assert capability is not None
        assert experience.source_id == sources[0].id
        assert capability.source_id == sources[1].id
        assert experience.review_status == ReviewStatus.PENDING_REVIEW
        assert capability.review_status == ReviewStatus.PENDING_REVIEW
        assert experience.embedding_ready is False
        assert capability.embedding_ready is False
        assert len(chunks_seen) > 1
        assert all(len(chunk) <= 2000 for chunk in chunks_seen)
        assert conclusion not in chunks_seen[0] and conclusion in chunks_seen[-1]
        assert conclusion in experience.data["result"]
        assert conclusion == experience.data["source_quote"]
        assert (
            experience.data["source_quote_sha256"]
            == hashlib.sha256(conclusion.encode()).hexdigest()
        )
        assert all(
            entry["quote"] in sources[0].content for entry in experience.data["source_passages"]
        )
        assert conclusion in experience.data["embedding_text"]
        assert all(source.status == SourceStatus.PENDING_REVIEW for source in refreshed_sources)

    await engine.dispose()


@pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL is not configured")
@pytest.mark.asyncio
async def test_feishu_reimport_retires_old_assets_and_interrupted_job_is_retryable() -> None:
    engine = create_async_engine(TEST_DATABASE_URL, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    workspace = uuid.uuid4()
    url = "https://example.feishu.cn/wiki/isolated-reimport-test"
    try:
        async with factory() as session:
            user = User(
                workspace_id=workspace, feishu_user_id=str(uuid.uuid4()), name="Source version test"
            )
            session.add(user)
            await session.flush()
            original = Source(
                workspace_id=workspace,
                imported_by_id=user.id,
                type=SourceType.FEISHU_DOC,
                purpose=SourcePurpose.EXPERIENCE,
                title="Version 1",
                content="生产故障恢复记录",
                source_url=url,
                status=SourceStatus.COMPLETED,
                freshness_status=SourceFreshness.CURRENT,
                content_version=1,
            )
            session.add(original)
            await session.flush()
            assets = [model(
                workspace_id=workspace, source_id=original.id, data={"name": "故障恢复"},
                review_status=ReviewStatus.VERIFIED, embedding_ready=True,
                source_version_at_review=1, embedding=[1.0] + [0.0] * 1023,
            ) for model in (Experience, Capability)]
            session.add_all(assets)
            await session.commit()
            retrieval = RetrievalService(session, workspace)
            old = await retrieval.retrieve("故障恢复")
            assert old["experiences"] and old["capabilities"]

            service = SourceService(session, workspace, user.id)
            new = await service.import_link(
                url=url, purpose=SourcePurpose.EXPERIENCE, customer_profile_id=None
            )
            assert new.source.id != original.id
            assert new.source.previous_version_id == original.id and new.source.content_version == 2
            assert original.freshness_status == SourceFreshness.UPDATED
            assert all(
                asset.review_status == ReviewStatus.SOURCE_UPDATED and not asset.embedding_ready
                for asset in assets
            )
            current = await retrieval.retrieve("故障恢复")
            assert not current["experiences"] and not current["capabilities"]
            duplicate = await service.import_link(
                url=url, purpose=SourcePurpose.EXPERIENCE, customer_profile_id=None
            )
            assert duplicate.job.id == new.job.id and not duplicate.should_start

            new.job.updated_at = datetime.now(UTC) - timedelta(
                seconds=SOURCE_JOB_TIMEOUT_SECONDS + 60
            )
            await session.commit()
            jobs = await service.latest_jobs([new.source.id])
            assert jobs[new.source.id].status == ProcessStatus.PENDING

            # A legacy job without a durable task still uses the old timeout path.
            await session.execute(delete(WorkflowTask).where(WorkflowTask.target_id == new.job.id))
            await session.commit()
            jobs = await service.latest_jobs([new.source.id])
            assert jobs[new.source.id].status == ProcessStatus.FAILED
            assert new.source.status == SourceStatus.FAILED
            retry = await service.retry(new.source.id)
            assert retry.job.id != new.job.id and retry.source.status == SourceStatus.PENDING
            assert (
                await session.scalar(
                    select(WorkflowTask).where(WorkflowTask.target_id == retry.job.id)
                )
                is not None
            )
    finally:
        await engine.dispose()
