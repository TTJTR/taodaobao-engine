import asyncio
import hashlib
import re
import uuid
from datetime import UTC, datetime

from sqlalchemy import select

from app.ai.embedding import content_fingerprint
from app.ai.token_budget import ACTIVE_TOKEN_BUDGET, BudgetExceededError, TokenBudget
from app.contracts.ai import AIEngine
from app.core.config import settings
from app.core.errors import AppError, ErrorCode
from app.db.database import get_session_factory
from app.db.models import (
    Capability,
    ContributionRole,
    ProcessStatus,
    ProfileStatus,
    ReviewStatus,
    Source,
    SourceChunkCheckpoint,
    SourceFreshness,
    SourcePurpose,
    SourceStatus,
    SourceType,
    WorkflowTask,
    WorkflowTaskStatus,
)
from app.db.repositories import (
    CapabilityRepository,
    CustomerProfileRepository,
    ExperienceRepository,
    ExpertContributionRepository,
    JobRepository,
    SourceRepository,
    UserRepository,
)
from app.integrations import FeishuAdapter
from app.integrations.docling_adapter import DoclingAdapter, rich_text_mime
from app.integrations.lightweight_document_parser import LightweightDocumentParser
from app.integrations.protocols import FeishuCollaborator
from app.services.ai_run_service import persist_last_ai_run
from app.services.source_files import MAX_SOURCE_TEXT_CHARACTERS
from app.services.source_service import SOURCE_JOB_TIMEOUT_SECONDS

SOURCE_CHUNK_CHARACTERS = 2000
_MATERIAL_PASSAGE = re.compile(
    r"(?:复盘结论|失败原因|根因|实际结果|实测|测试结果|验收结果|无法|否则|"
    r"(?:默认(?:值)?|建议范围|不超过|至少|低于|高于)\s*\d|"
    r"\d+(?:\.\d+)?\s*(?:%|毫秒|秒|分钟|小时|[KMG]i?B(?:/s)?|QPS|TPS))",
    re.IGNORECASE,
)


def source_chunks(text: str) -> list[str]:
    """Return contiguous original excerpts, preferring Markdown section boundaries."""
    chunks = []
    while len(text) > SOURCE_CHUNK_CHARACTERS:
        window = text[:SOURCE_CHUNK_CHARACTERS]
        headings = list(re.finditer(r"(?m)^#{1,6}[ \t]+", window))
        boundary = headings[-1].start() if headings else 0
        if boundary < SOURCE_CHUNK_CHARACTERS // 2:
            boundary = window.rfind("\n") + 1
        if boundary < SOURCE_CHUNK_CHARACTERS // 2:
            boundary = SOURCE_CHUNK_CHARACTERS
        chunk, text = text[:boundary], text[boundary:]
        if chunk.strip():
            chunks.append(chunk)
    if text.strip():
        chunks.append(text)
    return chunks


async def run_source_job(
    job_id: uuid.UUID,
    source_id: uuid.UUID,
    workspace_id: uuid.UUID,
    feishu_adapter: FeishuAdapter | None,
    ai_engine: AIEngine,
    access_token: str | None = None,
    *,
    task_id: uuid.UUID | None = None,
    lease_owner: str | None = None,
    bootstrap_error: Exception | None = None,
    extraction_error: Exception | None = None,
) -> None:
    session_factory = get_session_factory()
    async with session_factory() as session:
        jobs = JobRepository(session, workspace_id)
        sources = SourceRepository(session, workspace_id)
        job = await jobs.get(job_id)
        source = await sources.get(source_id)
        if job is None or source is None:
            return
        acceptable_statuses = (
            {ProcessStatus.PENDING, ProcessStatus.RUNNING} if task_id else {ProcessStatus.PENDING}
        )
        if job.status not in acceptable_statuses:
            return

        async def fence():
            return await _fence_source_task(session, task_id, lease_owner, source_id)

        async def stage(name, source_status):
            task = await fence()
            if task is not None:
                task.stage = name
            await _set_stage(session, job, source, name, source_status)

        try:
            async with asyncio.timeout(SOURCE_JOB_TIMEOUT_SECONDS):
                await stage("fetching", SourceStatus.FETCHING)
                if bootstrap_error is not None:
                    raise bootstrap_error
                collaborators: tuple[FeishuCollaborator, ...] = ()
                if source.type == SourceType.FEISHU_DOC and (not task_id or not source.content):
                    if feishu_adapter is None:
                        raise RuntimeError(
                            "Feishu adapter is required for a Feishu document source"
                        )
                    if access_token is None:
                        document = await feishu_adapter.fetch_document(source.source_url or "")
                    else:
                        document = await feishu_adapter.fetch_document(
                            source.source_url or "", access_token
                        )
                    await fence()
                    collaborators = await _resolve_collaborator_names(
                        session,
                        workspace_id,
                        document.collaborators,
                    )
                    source.title = document.title
                    source.content = document.content
                    visible_authors = [item.name for item in collaborators if item.is_owner]
                    source.author = "、".join(dict.fromkeys(visible_authors)) or document.author
                    source.source_url = document.source_url
                    source.source_updated_at = _parse_datetime(document.source_updated_at)
                    source.synced_at = datetime.now(UTC)
                    if task_id:
                        await _record_source_contributors(
                            session, workspace_id, source, collaborators
                        )
                    await session.commit()

                await stage("parsing", SourceStatus.PARSING)
                if source.type == SourceType.LOCAL_FILE and source.content is None:
                    await session.refresh(source, attribute_names=["upload_payload"])
                    payload = source.upload_payload
                    if (
                        not payload
                        or hashlib.sha256(payload).hexdigest() != source.file_info["file_sha256"]
                    ):
                        raise ValueError("上传原件不存在或文件指纹不符")
                    parsed, coverage = await asyncio.to_thread(
                        (
                            DoclingAdapter()
                            if settings.use_docling
                            else LightweightDocumentParser()
                        ).parse_source_text,
                        payload,
                        source.file_info["mime_type"],
                    )
                    await fence()
                    source.file_info = {
                        **source.file_info,
                        **coverage,
                        "text_sha256": hashlib.sha256(parsed.encode("utf8")).hexdigest(),
                    }
                    if len(parsed) <= MAX_SOURCE_TEXT_CHARACTERS:
                        source.content = parsed
                        source.upload_payload = (
                            None  # The persisted normalized text is used for retries.
                        )
                    await session.commit()
                    if len(parsed) > MAX_SOURCE_TEXT_CHARACTERS:
                        raise ValueError("资料提取正文超过 200,000 字符，请分成多个文件上传")
                raw_text = (source.content or "").strip()
                if not raw_text:
                    raise ValueError("资料没有可提取的正文，请核对原件中的图片或扫描页")
                source.content_fingerprint = content_fingerprint(raw_text)
                await stage("extracting", SourceStatus.EXTRACTING)
                if extraction_error is not None:
                    raise extraction_error

                manifest = (source.file_info or {}).get("_docling_chunks")
                if settings.use_docling and source.purpose in (
                    SourcePurpose.EXPERIENCE,
                    SourcePurpose.CAPABILITY,
                ):
                    fingerprint = hashlib.sha256(source.content.encode()).hexdigest()
                    if not manifest or source.file_info.get("text_sha256") != fingerprint:
                        mime = rich_text_mime(raw_text)
                        _, metadata = await asyncio.to_thread(
                            DoclingAdapter().parse_source_text, source.content.encode(), mime
                        )
                        await fence()
                        source.file_info = {
                            **(source.file_info or {}),
                            **metadata,
                            "text_sha256": fingerprint,
                        }
                        manifest = metadata["_docling_chunks"]
                    chunks = [item["text"] for item in manifest]
                    if any(
                        hashlib.sha256(m["text"].encode()).hexdigest() != m["chunk_sha256"]
                        for m in manifest
                    ):
                        raise ValueError("资料分块指纹不一致，已停止提取")
                else:
                    chunks = source_chunks(raw_text)

                if source.purpose == SourcePurpose.EXPERIENCE:
                    drafts = await _extract_chunks(
                        session, source, chunks, ai_engine, fence, durable=bool(task_id)
                    )
                    await fence()
                    draft = _merge_experience_drafts(drafts)
                    draft.update(
                        _experience_provenance(raw_text, source.content_version, drafts, chunks)
                    )
                    if draft["source_passages"]:
                        original = "\n".join(item["quote"] for item in draft["source_passages"])
                        draft["embedding_text"] = (
                            f"{draft['name']}\n{original}\n{draft.get('embedding_text') or ''}"
                        )
                    experiences = ExperienceRepository(session, workspace_id)
                    asset = await experiences.get_by_source(source.id)
                    if asset is None:
                        asset = await experiences.create(
                            source_id=source.id,
                            data=draft,
                            review_status=ReviewStatus.PENDING_REVIEW,
                            embedding_ready=False,
                        )
                    else:
                        asset.data = draft
                        asset.review_status = ReviewStatus.PENDING_REVIEW
                        asset.embedding_ready = False
                elif source.purpose == SourcePurpose.CAPABILITY:
                    drafts = await _extract_chunks(
                        session,
                        source,
                        chunks,
                        ai_engine,
                        fence,
                        durable=bool(task_id),
                    )
                    await fence()
                    capabilities = CapabilityRepository(session, workspace_id)
                    existing = await capabilities.list_by_source(source.id)
                    for index, draft in enumerate(drafts):
                        if index < len(existing):
                            asset = existing[index]
                            asset.data = draft
                            asset.review_status = ReviewStatus.PENDING_REVIEW
                            asset.embedding_ready = False
                        else:
                            session.add(
                                Capability(
                                    workspace_id=workspace_id,
                                    source_id=source.id,
                                    data=draft,
                                    review_status=ReviewStatus.PENDING_REVIEW,
                                    embedding_ready=False,
                                )
                            )
                    for stale in existing[len(drafts) :]:
                        stale.is_deleted = True

                task = await fence()
                if not task_id or source.type != SourceType.FEISHU_DOC:
                    await _record_source_contributors(session, workspace_id, source, collaborators)

                source.status = SourceStatus.PENDING_REVIEW
                job.status = ProcessStatus.COMPLETED
                job.stage = "pending_review"
                job.finished_at = datetime.now(UTC)
                _finish_task(task, WorkflowTaskStatus.COMPLETED, job)
                await session.commit()
        except SourceLeaseLost:
            await session.rollback()
        except Exception as exc:
            await session.rollback()
            job = await jobs.get(job_id)
            source = await sources.get(source_id)
            if job is None or source is None:
                return
            try:
                task = await fence()
            except SourceLeaseLost:
                return
            persist_last_ai_run(
                session,
                workspace_id,
                ai_engine,
                target_type="source",
                target_id=source.id,
                input_summary={"stage": job.stage, "failed": True},
            )
            source.status = SourceStatus.FAILED
            upstream_status = getattr(getattr(exc, "response", None), "status_code", None)
            if upstream_status == 403:
                source.freshness_status = SourceFreshness.PERMISSION_DENIED
            elif upstream_status == 404:
                source.freshness_status = SourceFreshness.DELETED
            job.status = ProcessStatus.FAILED
            job.stage = "failed"
            job.error_code = (
                exc.code.value
                if isinstance(exc, AppError)
                else ErrorCode.SOURCE_TEMPORARILY_UNAVAILABLE.value
            )
            if isinstance(exc, TimeoutError):
                job.error_summary = "资料处理超时，请重试或减少单份资料的正文长度。"
            elif isinstance(exc, BudgetExceededError):
                job.error_summary = "资料处理超过单次 Token 预算，请分次导入。"
            else:
                job.error_summary = (
                    (exc.message if isinstance(exc, AppError) else str(exc)) or type(exc).__name__
                )[:1000]
            job.retry_count += 1
            job.finished_at = datetime.now(UTC)
            _finish_task(task, WorkflowTaskStatus.FAILED, job)
            await session.commit()


class SourceLeaseLost(RuntimeError):
    pass


async def _fence_source_task(session, task_id, owner, source_id):
    if task_id is None:
        return None
    task = await session.scalar(
        select(WorkflowTask)
        .where(WorkflowTask.id == task_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if task is None or task.lease_owner != owner or task.status != WorkflowTaskStatus.RUNNING:
        raise SourceLeaseLost()
    active = await session.scalar(
        select(Source.id)
        .where(
            Source.id == source_id,
            Source.workspace_id == task.workspace_id,
            Source.is_deleted.is_(False),
        )
        .with_for_update()
    )
    if active is None:
        raise SourceLeaseLost()
    return task


def _finish_task(task, status, job):
    if task is None:
        return
    task.status = status
    task.stage = job.stage
    task.lease_owner = None
    task.lease_expires_at = None
    task.finished_at = job.finished_at
    task.error_code = job.error_code
    task.error_summary = job.error_summary


async def _extract_chunks(session, source, chunks, engine, fence, *, durable: bool):
    drafts = []
    budget = ACTIVE_TOKEN_BUDGET.get() or TokenBudget()
    token = ACTIVE_TOKEN_BUDGET.set(budget)
    try:
        for index, chunk in enumerate(chunks, start=1):
            key = (
                source.id,
                source.content_version,
                index,
                hashlib.sha256(chunk.encode("utf8")).hexdigest(),
                source.purpose.value,
            )
            saved = await session.get(SourceChunkCheckpoint, key) if durable else None
            if saved is not None:
                drafts.extend(saved.result)
                continue
            if durable:
                await fence()
                await session.commit()
            if source.purpose == SourcePurpose.EXPERIENCE:
                fresh = [
                    _normalize_experience(await engine.extract_experience(chunk, str(source.id)))
                ]
            else:
                fresh = [
                    _normalize_capability(item)
                    for item in await engine.extract_capabilities(chunk, str(source.id))
                ]
                for item in fresh:
                    if len(chunks) > 1:
                        item["source_chunk"] = chunk
            manifest = (
                (source.file_info or {}).get("_docling_chunks") if settings.use_docling else None
            )
            meta = manifest[index - 1] if manifest else None
            for item in fresh:
                if meta:
                    item["source_location"] = {
                        k: meta[k] for k in ("headings", "pages", "page", "items", "chunk_sha256")
                    }
                quote = item.get("source_quote")
                if (
                    isinstance(quote, str)
                    and quote.strip()
                    and quote in chunk
                    and (not meta or (quote in meta["body"] and quote in source.content))
                ):
                    digest = hashlib.sha256(quote.encode("utf8")).hexdigest()
                    item.update(source_quote_sha256=digest, source_anchor=f"sha256:{digest}")
                else:
                    item.update(source_quote=None, source_quote_sha256=None, source_anchor=None)
            await fence()
            persist_last_ai_run(
                session,
                source.workspace_id,
                engine,
                target_type="source",
                target_id=source.id,
                input_summary={
                    "purpose": source.purpose.value,
                    "characters": len(chunk),
                    "chunk": index,
                    "chunk_count": len(chunks),
                },
            )
            if durable:
                session.add(
                    SourceChunkCheckpoint(
                        source_id=key[0],
                        source_version=key[1],
                        chunk_index=key[2],
                        chunk_sha256=key[3],
                        job_kind=key[4],
                        result=fresh,
                    )
                )
                await session.commit()
            drafts.extend(fresh)
    finally:
        ACTIVE_TOKEN_BUDGET.reset(token)
    return drafts


async def run_profile_job(
    job_id: uuid.UUID,
    profile_id: uuid.UUID,
    workspace_id: uuid.UUID,
    ai_engine: AIEngine,
) -> None:
    session_factory = get_session_factory()
    async with session_factory() as session:
        jobs = JobRepository(session, workspace_id)
        profiles = CustomerProfileRepository(session, workspace_id)
        sources = SourceRepository(session, workspace_id)
        job = await jobs.get(job_id)
        profile = await profiles.get(profile_id)
        if job is None or profile is None:
            return
        try:
            job.status = ProcessStatus.RUNNING
            job.stage = "collecting_sources"
            await session.commit()
            source_items = [
                source
                for source_id in profile.source_ids
                if (source := await sources.get(source_id)) is not None and source.content
            ]
            supplemental = str(profile.profile.get("supplemental_text") or "").strip()
            parts = [source.content or "" for source in source_items]
            if supplemental:
                parts.append(supplemental)
            if not parts:
                raise ValueError("profile generation has no usable source content")
            job.stage = "extracting"
            await session.commit()
            source_ids = [str(source.id) for source in source_items]
            if not source_ids:
                source_ids = [f"profile-supplement:{profile.id}"]
            draft = await ai_engine.extract_profile("\n\n".join(parts), source_ids)
            persist_last_ai_run(
                session,
                workspace_id,
                ai_engine,
                target_type="customer_profile",
                target_id=profile.id,
                input_summary={
                    "source_count": len(source_items),
                    "has_supplement": bool(supplemental),
                },
            )
            # The profile name is user-managed. Extraction only updates the draft fields.
            draft.pop("customer_name", None)
            current_problems = draft.pop("current_problems", [])
            draft["current_problem"] = "；".join(_as_list(current_problems)) or None
            draft.pop("profile_status", None)
            profile.profile = draft
            profile.status = ProfileStatus.PENDING_CONFIRMATION
            profile.confirmed_by_id = None
            profile.confirmed_at = None
            job.status = ProcessStatus.COMPLETED
            job.stage = "pending_confirmation"
            job.finished_at = datetime.now(UTC)
            await session.commit()
        except Exception as exc:
            await session.rollback()
            job = await jobs.get(job_id)
            if job is not None:
                persist_last_ai_run(
                    session,
                    workspace_id,
                    ai_engine,
                    target_type="customer_profile",
                    target_id=profile_id,
                    input_summary={"stage": job.stage, "failed": True},
                )
                job.status = ProcessStatus.FAILED
                job.stage = "failed"
                job.error_code = ErrorCode.MODEL_TEMPORARILY_UNAVAILABLE.value
                job.error_summary = str(exc)[:1000]
                job.retry_count += 1
                job.finished_at = datetime.now(UTC)
                await session.commit()


async def _set_stage(session, job, source, stage: str, source_status: SourceStatus) -> None:
    job.status = ProcessStatus.RUNNING
    job.stage = stage
    source.status = source_status
    await session.commit()


def _parse_datetime(value: str | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _as_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    return [str(value)] if str(value).strip() else []


def _normalize_experience(draft: dict) -> dict:
    normalized = dict(draft)
    for field in ("prerequisites", "risks", "applicable_conditions"):
        normalized[field] = _as_list(normalized.get(field))
    return normalized


def _merge_experience_drafts(drafts: list[dict]) -> dict:
    if len(drafts) == 1:
        return drafts[0]
    merged = dict(drafts[0])
    for field in ("applicable_problem", "solution", "result", "follow_up_foundation"):
        values = dict.fromkeys(draft[field] for draft in drafts if draft.get(field))
        merged[field] = "\n".join(values) or None
    for field in ("prerequisites", "risks", "applicable_conditions", "tags"):
        merged[field] = list(
            dict.fromkeys(value for draft in drafts for value in _as_list(draft.get(field)))
        )
    cited = next((draft for draft in reversed(drafts) if draft.get("source_quote")), {})
    merged["source_quote"] = cited.get("source_quote")
    merged["source_anchor"] = cited.get("source_anchor")
    merged.pop("source_location", None)
    if cited.get("source_location"):
        merged["source_location"] = cited["source_location"]
    statuses = {draft.get("evidence_status", "unclear") for draft in drafts}
    merged["evidence_status"] = statuses.pop() if len(statuses) == 1 else "unclear"
    # Prioritize the result so a late conclusion survives the embedding provider's input cap.
    merged["embedding_text"] = "\n".join(
        merged[field]
        for field in ("name", "result", "applicable_problem", "solution")
        if merged.get(field)
    )
    return merged


def _experience_provenance(text: str, version: int, drafts: list[dict], chunks: list[str]) -> dict:
    """Anchor model quotes and retain material late passages directly from the source."""
    quotes = []
    for part in drafts:
        quote = part.get("source_quote")
        if isinstance(quote, str) and quote.strip() and quote in text:
            quotes.append(quote)
    offset = 0
    tail_passages = []
    for line in text.splitlines(keepends=True):
        candidate = line.strip()
        if offset + len(line) > len(text) // 2 and 0 < len(candidate) <= SOURCE_CHUNK_CHARACTERS:
            if _MATERIAL_PASSAGE.search(candidate):
                tail_passages.append(candidate)
        offset += len(line)
    if len(chunks) > 1 and not tail_passages:
        # Preserve the closing passage even when the document uses no standard result labels.
        if chunks[-1].strip() in text:
            tail_passages.append(chunks[-1].strip())
    primary = (quotes or tail_passages or [None])[-1]
    unique = dict.fromkeys([*tail_passages, *quotes])
    return {
        "source_quote": primary,
        "source_anchor": f"sha256:{hashlib.sha256(primary.encode('utf8')).hexdigest()}"
        if primary
        else None,
        "source_quote_sha256": hashlib.sha256(primary.encode("utf8")).hexdigest()
        if primary
        else None,
        "source_passages": [
            {
                "quote": quote,
                "quote_sha256": hashlib.sha256(quote.encode("utf8")).hexdigest(),
                "source_version": version,
                **next(
                    (
                        {"source_location": d["source_location"]}
                        for d in drafts
                        if d.get("source_quote") == quote and "source_location" in d
                    ),
                    {},
                ),
            }
            for quote in unique
            if quote
        ],
    }


def _normalize_capability(draft: dict) -> dict:
    normalized = dict(draft)
    for field in ("inputs", "outputs", "prerequisites", "limitations", "tags"):
        normalized[field] = _as_list(normalized.get(field))
    return normalized


async def _record_source_contributors(
    session,
    workspace_id,
    source,
    collaborators: tuple[FeishuCollaborator, ...] = (),
) -> None:
    users = UserRepository(session, workspace_id)
    records: list[tuple[uuid.UUID, ContributionRole]] = []
    for collaborator in collaborators:
        user = await users.get_by_feishu_user_id(collaborator.feishu_user_id)
        if user is None:
            user = await users.create(
                feishu_user_id=collaborator.feishu_user_id,
                name=collaborator.name,
                avatar=None,
            )
        role = (
            ContributionRole.SOURCE_AUTHOR
            if collaborator.is_owner
            else ContributionRole.ASSET_CONTRIBUTOR
        )
        records.append((user.id, role))
    if not records and source.author:
        author = await users.get_by_name(source.author)
        if author is not None:
            records.append((author.id, ContributionRole.SOURCE_AUTHOR))
    if not records:
        records.append((source.imported_by_id, ContributionRole.ASSET_CONTRIBUTOR))

    repository = ExpertContributionRepository(session, workspace_id)
    values = {
        "asset_type": source.purpose.value,
        "asset_id": None,
        "title": source.title,
        "tags": source.tags,
    }
    for user_id, role in dict.fromkeys(records):
        existing = await repository.get_for_user_source_role(user_id, source.id, role)
        if existing is None:
            await repository.create(user_id=user_id, source_id=source.id, role=role, **values)
        else:
            await repository.update(existing, **values)


async def _resolve_collaborator_names(
    session,
    workspace_id,
    collaborators: tuple[FeishuCollaborator, ...],
) -> tuple[FeishuCollaborator, ...]:
    """Prefer previously verified workspace names over Feishu's restricted placeholders."""
    users = UserRepository(session, workspace_id)
    resolved: list[FeishuCollaborator] = []
    for collaborator in collaborators:
        known_user = await users.get_by_feishu_user_id(collaborator.feishu_user_id)
        name = collaborator.name
        if known_user is not None and "姓名受限" in name:
            name = known_user.name
        resolved.append(
            FeishuCollaborator(
                feishu_user_id=collaborator.feishu_user_id,
                name=name,
                permission=collaborator.permission,
                is_owner=collaborator.is_owner,
            )
        )
    return tuple(resolved)
