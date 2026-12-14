import asyncio
import base64
import hashlib
import io
import json
import os
import re
import uuid
import zipfile
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from defusedxml import ElementTree
from pydantic import BaseModel, ConfigDict, Field
from pypdf import PdfReader
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.ai.token_budget import ACTIVE_TOKEN_BUDGET, BudgetExceededError, TokenBudget
from app.core.config import settings
from app.core.errors import AppError, ErrorCode
from app.db.database import create_session_factory
from app.db.models import (
    Capability,
    CustomerProfile,
    Experience,
    IntelligenceSnapshot,
    RawArtifact,
    RawArtifactKind,
    RawArtifactStatus,
    ResponseEvidenceStatus,
    ResponseMatrix,
    ResponseMatrixItem,
    ResponseMatrixItemVersion,
    ReviewStatus,
    Source,
    SourceFreshness,
    SourceStatus,
    TenderDocument,
    TenderParseStatus,
    TenderParseVersion,
    TenderRequirement,
    TenderRequirementStatus,
    TenderRequirementVersion,
    WorkflowTask,
    WorkflowTaskStatus,
)
from app.services.matrix_origin import current_matrix_origins
from app.services.matrix_verification import (
    qualitative_points,
    recovery_metrics,
    verify_qualitative_with_model,
    verify_requirement,
    verify_with_model,
)
from app.services.retrieval_service import RetrievalService, is_administrative_clause
from app.services.tender_parse_worker import read_and_validate_tender_source

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_ARCHIVE_UNCOMPRESSED = 30 * 1024 * 1024


@dataclass(frozen=True)
class MatrixClause:
    id: uuid.UUID
    text: str
    version: int


@dataclass(frozen=True)
class MatrixSource:
    id: uuid.UUID
    content: str | None
    content_version: int


SUPPORTED_MIME = {
    "application/pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "text/plain": "txt",
}


class RequirementCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requirement_text: str = Field(min_length=1, max_length=20_000)
    category: str = Field(min_length=1, max_length=64)
    is_mandatory: bool
    acceptance_condition: str | None = Field(default=None, max_length=20_000)
    metrics: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    ambiguities: list[str] = Field(default_factory=list, max_length=100)
    recommended_action: str | None = Field(default=None, max_length=20_000)
    source_location: dict[str, Any]


def extract_requirement_candidate(node: dict[str, Any]) -> RequirementCandidate | None:
    text_value = str(node.get("text", "")).strip()
    if node.get("node_type") == "heading" or (
        len(text_value) < 8 and not (node.get("location") or {}).get("table_row")
    ):
        return None
    source_location = deepcopy(node.get("location"))
    _validate_document_location(source_location)
    category = _requirement_category(text_value)
    mandatory = bool(
        re.search(r"(?:^|\s)[★*]\s*|必须|应当|不得|须|否则拒绝|废标|shall|must", text_value, re.I)
    )
    metrics = _extract_requirement_metrics(text_value)
    acceptance = _acceptance_condition(text_value)
    ambiguities = _requirement_ambiguities(text_value)
    action = _recommended_action(category, mandatory, ambiguities)
    return RequirementCandidate(
        requirement_text=text_value,
        category=category,
        is_mandatory=mandatory,
        acceptance_condition=acceptance,
        metrics=metrics,
        ambiguities=ambiguities,
        recommended_action=action,
        source_location=source_location,
    )


def _requirement_category(text_value: str) -> str:
    categories = (
        ("compliance", r"合规|法律|法规|保密|等保|审计|数据安全"),
        ("qualification", r"资质|证书|认证|注册资本"),
        ("case_study", r"案例|业绩|成功项目|合同证明"),
        ("delivery", r"交付|工期|上线|实施|培训|售后|质保"),
        ("commercial", r"报价|价格|万元|付款|发票|商务"),
        ("technical", r"技术|系统|接口|并发|性能|响应时间|吞吐"),
    )
    return next(
        (category for category, pattern in categories if re.search(pattern, text_value)),
        "general",
    )


def _extract_requirement_metrics(text_value: str) -> list[dict[str, str]]:
    patterns = (
        (
            "date",
            r"(?<!\d)\d{4}\s*年\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*日)?|(?<!\d)\d{4}[-/]\d{1,2}(?:[-/]\d{1,2})?",
        ),
        ("duration", r"\d+(?:\.\d+)?\s*(?:个?工作日|日内|天|周|个月|月|年)"),
        ("amount", r"\d+(?:\.\d+)?\s*(?:万元|亿元|元)"),
        ("percentage", r"\d+(?:\.\d+)?\s*%"),
        ("performance", r"\d+(?:\.\d+)?\s*(?:万)?(?:并发|QPS|TPS|ms|毫秒|秒)"),
    )
    metrics = [
        {
            "type": name.lower(),
            "value": metric.value,
            "unit": metric.unit,
            "operator": metric.operator,
        }
        for name, metric in recovery_metrics(text_value).items()
        if metric.value is not None
    ]
    seen = set()
    date_spans = [match.span() for match in re.finditer(patterns[0][1], text_value)]
    for metric_type, pattern in patterns:
        for match in re.finditer(pattern, text_value, re.I):
            if metric_type == "duration" and any(
                match.start() < end and start < match.end() for start, end in date_spans
            ):
                continue
            value = match.group(0).strip()
            key = (metric_type, value)
            if key not in seen:
                metrics.append({"type": metric_type, "value": value})
                seen.add(key)
    return metrics


def _acceptance_condition(text_value: str) -> str | None:
    match = re.search(
        r"(?:验收|通过标准|应达到|不低于|不少于|不超过|至少)[：:]?([^。；;]+)",
        text_value,
    )
    return match.group(0).strip() if match else None


def _requirement_ambiguities(text_value: str) -> list[str]:
    ambiguities = []
    if re.search(r"适当|相关|必要时|原则上|等(?:要求|内容|功能)?(?:[。；;]|$)", text_value):
        ambiguities.append("范围或判定标准不明确，需要招标方澄清")
    if re.search(r"行业领先|先进|成熟|友好|高性能", text_value) and not re.search(
        r"\d", text_value
    ):
        ambiguities.append("存在主观描述但缺少可量化验收指标")
    return ambiguities


def _recommended_action(category: str, mandatory: bool, ambiguities: list[str]) -> str | None:
    actions = []
    if category == "compliance":
        actions.append("需法务或合规负责人复核")
    if category in {"qualification", "case_study"}:
        actions.append("需准备可核验的资质或案例证明")
    if mandatory:
        actions.append("纳入强制条款逐项响应检查")
    if ambiguities:
        actions.append("投标前提交澄清问题")
    return "；".join(actions) or None


def extract_tender_text(
    *, pasted_text: str | None, content_base64: str | None, mime_type: str | None
) -> str:
    if pasted_text:
        return pasted_text.strip()
    try:
        raw = base64.b64decode(content_base64 or "", validate=True)
    except ValueError as exc:
        raise AppError(
            ErrorCode.TENDER_FILE_UNSAFE, "文件不是有效的 Base64", status_code=422
        ) from exc
    if not raw or len(raw) > MAX_FILE_BYTES:
        raise AppError(ErrorCode.TENDER_FILE_UNSAFE, "文件为空或超过 5 MiB", status_code=422)
    kind = SUPPORTED_MIME.get(mime_type or "")
    if kind == "txt":
        return raw.decode("utf-8", errors="strict").strip()
    if kind == "pdf":
        try:
            reader = PdfReader(io.BytesIO(raw), strict=True)
            if len(reader.pages) > 300:
                raise ValueError("too many pages")
            return "\n".join((page.extract_text() or "") for page in reader.pages).strip()
        except Exception as exc:
            raise AppError(
                ErrorCode.TENDER_FILE_UNSAFE, "PDF 解析失败或文件不安全", status_code=422
            ) from exc
    if kind in {"docx", "xlsx", "pptx"}:
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                entries = archive.infolist()
                if (
                    len(entries) > 5000
                    or sum(item.file_size for item in entries) > MAX_ARCHIVE_UNCOMPRESSED
                ):
                    raise ValueError("archive expansion limit exceeded")
                prefixes = {
                    "docx": ("word/",),
                    "xlsx": ("xl/sharedStrings.xml", "xl/worksheets/"),
                    "pptx": ("ppt/slides/",),
                }[kind]
                chunks: list[str] = []
                for entry in entries:
                    if not entry.filename.endswith(".xml") or not entry.filename.startswith(
                        prefixes
                    ):
                        continue
                    root = ElementTree.fromstring(archive.read(entry))
                    text = " ".join(
                        node.text.strip() for node in root.iter() if node.text and node.text.strip()
                    )
                    if text:
                        chunks.append(text)
                return "\n".join(chunks).strip()
        except (zipfile.BadZipFile, ValueError, ElementTree.ParseError) as exc:
            raise AppError(
                ErrorCode.TENDER_FILE_UNSAFE, "Office 文件解析失败或文件不安全", status_code=422
            ) from exc
    raise AppError(ErrorCode.TENDER_FILE_UNSAFE, "不支持的招标文件类型", status_code=415)


def split_requirements(text: str) -> list[str]:
    candidates = re.split(r"(?:\r?\n)+|(?<=[。；;])", text)
    normalized = [" ".join(item.split()).strip(" -•\t") for item in candidates]
    requirements = [item for item in normalized if len(item) >= 8]
    return list(dict.fromkeys(requirements))[:300]


def _tokens(text: str) -> set[str]:
    latin = re.findall(r"[a-zA-Z0-9_]{2,}", text.lower())
    chinese = re.findall(r"[\u4e00-\u9fff]{2,}", text)
    bigrams = [token[index : index + 2] for token in chinese for index in range(len(token) - 1)]
    return set(latin + bigrams)


def _validate_document_location(location) -> None:
    if not isinstance(location, dict):
        raise AppError(ErrorCode.EVIDENCE_LOCATION_INVALID, "要求缺少原文位置", status_code=422)
    if location.get("schema_version") != "document-location-v1":
        raise AppError(ErrorCode.EVIDENCE_LOCATION_INVALID, "原文位置版本无效", status_code=422)
    if not re.fullmatch(r"[a-f0-9]{64}", str(location.get("quote_hash", ""))):
        raise AppError(ErrorCode.EVIDENCE_LOCATION_INVALID, "原文引文指纹无效", status_code=422)
    required = {
        "pdf_page": ("page",),
        "docx_paragraph": ("paragraph_index",),
        "xlsx_cell": ("sheet", "cell_range"),
        "pptx_shape": ("slide", "shape_id"),
        "plain_text": ("start_offset", "end_offset"),
    }
    kind = location.get("kind")
    if kind not in required or any(location.get(field) is None for field in required[kind]):
        raise AppError(ErrorCode.EVIDENCE_LOCATION_INVALID, "原文位置字段不完整", status_code=422)


def _evidence_link(row: dict) -> dict:
    return {
        "asset_id": str(row["id"]),
        "source_id": str(row["source_id"]),
        "source_snapshot": row.get("source_snapshot", {}),
        "match_reasons": row.get("match_reasons", []),
    }


def _safe_upload_filename(filename: str) -> str:
    normalized = filename.strip().replace("\\", "/")
    safe = normalized.rsplit("/", maxsplit=1)[-1]
    if not safe or safe != normalized or len(safe) > 500 or "\x00" in safe:
        raise AppError(ErrorCode.TENDER_FILE_UNSAFE, "招标文件名不安全", status_code=422)
    return safe


def _persist_tender_artifact(
    payload: bytes,
    *,
    workspace_id: uuid.UUID,
    content_sha256: str,
    filename: str,
    storage_root: Path | None = None,
) -> Path:
    root = (storage_root or settings.tender_storage_root).resolve()
    workspace_root = (root / str(workspace_id)).resolve()
    if not workspace_root.is_relative_to(root):
        raise AppError(ErrorCode.TENDER_FILE_UNSAFE, "招标存储目录无效", status_code=500)
    workspace_root.mkdir(parents=True, exist_ok=True)
    suffix = Path(filename).suffix.lower()
    destination = (workspace_root / f"{content_sha256}{suffix}").resolve()
    if not destination.is_relative_to(workspace_root):
        raise AppError(ErrorCode.TENDER_FILE_UNSAFE, "招标存储路径无效", status_code=500)
    if destination.exists():
        if destination.stat().st_size != len(payload):
            raise AppError(
                ErrorCode.TENDER_FILE_UNSAFE,
                "已存储招标制品大小不一致",
                status_code=409,
            )
        return destination
    temporary = workspace_root / f".{content_sha256}.{uuid.uuid4().hex}.upload"
    try:
        temporary.write_bytes(payload)
        temporary.chmod(0o600)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination


def _technical_priority(requirement):
    metrics = getattr(requirement, "metrics", None) or _extract_requirement_metrics(
        requirement.requirement_text
    )
    measurable = any(
        metric.get("type") in {"performance", "percentage", "rpo", "rto"} for metric in metrics
    )
    technical = getattr(requirement, "category", None) in {"technical", "performance", "security"}
    return (not measurable, not technical)


class TenderService:
    def __init__(self, session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID) -> None:
        self.session = session
        self.workspace_id = workspace_id
        self.user_id = user_id

    def _filters(self, model) -> tuple:
        return model.workspace_id == self.workspace_id, model.is_deleted.is_(False)

    async def _get(self, model, entity_id: uuid.UUID):
        entity = await self.session.scalar(
            select(model).where(model.id == entity_id, *self._filters(model))
        )
        if entity is None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "资源不存在", status_code=404)
        return entity

    async def create_tender(
        self,
        *,
        title: str,
        customer_profile_id: uuid.UUID | None,
        pasted_text: str | None,
        content_base64: str | None,
        filename: str | None,
        mime_type: str | None,
    ) -> TenderDocument:
        if customer_profile_id:
            await self._get(CustomerProfile, customer_profile_id)
        locations = []
        if settings.use_docling:
            from app.services.tender_parse_worker import (
                DEFAULT_PARSE_TIMEOUT_SECONDS,
                _parse_docling_subprocess,
                read_and_validate_tender_source,
            )

            kind = "text/plain" if pasted_text else mime_type or "text/plain"
            try:
                payload = (
                    pasted_text.encode()
                    if pasted_text
                    else base64.b64decode(content_base64 or "", validate=True)
                )
                read_and_validate_tender_source(payload, kind, filename)
                ir = await asyncio.wait_for(
                    _parse_docling_subprocess(payload, kind, filename),
                    DEFAULT_PARSE_TIMEOUT_SECONDS,
                )
            except (TimeoutError, ValueError, RuntimeError) as exc:
                raise AppError(
                    ErrorCode.TENDER_FILE_UNSAFE,
                    "文档转换失败，请检查格式与解析配置",
                    status_code=422,
                ) from exc
            text = "\n".join(n.text for n in ir.nodes)
            rows = [n for n in ir.nodes if n.node_type != "heading" and n.text.strip()]
            requirements = [n.text for n in rows]
            locations = [n.location for n in rows]
        else:
            text = extract_tender_text(
                pasted_text=pasted_text, content_base64=content_base64, mime_type=mime_type
            )
            requirements = split_requirements(text)
        if not requirements:
            raise AppError(
                ErrorCode.TENDER_REQUIREMENT_EMPTY, "未提取到有效需求项", status_code=422
            )
        tender = TenderDocument(
            workspace_id=self.workspace_id,
            created_by_id=self.user_id,
            title=title.strip(),
            customer_profile_id=customer_profile_id,
            source_filename=filename,
            source_mime_type=mime_type or "text/plain",
            source_fingerprint=hashlib.sha256(text.encode()).hexdigest(),
            content_text=text,
            status="ready",
        )
        self.session.add(tender)
        await self.session.flush()
        for sequence, requirement in enumerate(requirements, 1):
            self.session.add(
                TenderRequirement(
                    workspace_id=self.workspace_id,
                    tender_id=tender.id,
                    sequence=sequence,
                    requirement_text=requirement,
                    category="general",
                    mandatory=bool(re.search(r"必须|应当|不得|须|shall|must", requirement, re.I)),
                    source_location={
                        "sequence": sequence,
                        **(locations[sequence - 1] if locations else {}),
                    },
                    status=TenderRequirementStatus.AI_DRAFT,
                )
            )
        await self.session.commit()
        await self.session.refresh(tender)
        return tender

    async def create_uploaded_tender(
        self,
        *,
        title: str,
        customer_profile_id: uuid.UUID | None,
        payload: bytes,
        filename: str,
        mime_type: str,
    ) -> tuple[TenderDocument, RawArtifact]:
        if customer_profile_id:
            await self._get(CustomerProfile, customer_profile_id)
        safe_filename = _safe_upload_filename(filename)
        validated = read_and_validate_tender_source(payload, mime_type, safe_filename)
        content_sha256 = hashlib.sha256(validated).hexdigest()
        storage_path = _persist_tender_artifact(
            validated,
            workspace_id=self.workspace_id,
            content_sha256=content_sha256,
            filename=safe_filename,
        )
        artifact_key = hashlib.sha256(
            f"tender_file:{content_sha256}:{mime_type}".encode()
        ).hexdigest()
        artifact = await self.session.scalar(
            select(RawArtifact).where(
                RawArtifact.workspace_id == self.workspace_id,
                RawArtifact.artifact_key == artifact_key,
                RawArtifact.is_deleted.is_(False),
            )
        )
        now = datetime.now(UTC)
        if artifact is None:
            artifact = RawArtifact(
                workspace_id=self.workspace_id,
                artifact_key=artifact_key,
                kind=RawArtifactKind.TENDER_FILE,
                status=RawArtifactStatus.CAPTURED,
                provider="user_upload",
                source_filename=safe_filename,
                mime_type=mime_type,
                content_sha256=content_sha256,
                byte_size=len(validated),
                storage_uri=storage_path.as_uri(),
                captured_at=now,
                security_report={
                    "signature_valid": True,
                    "size_within_limit": True,
                    "mime_type": mime_type,
                },
                metadata_snapshot={"title": title.strip(), "upload_mode": "binary"},
            )
            self.session.add(artifact)
            await self.session.flush()
        elif (
            artifact.content_sha256 != content_sha256
            or artifact.byte_size != len(validated)
            or artifact.mime_type != mime_type
        ):
            raise AppError(
                ErrorCode.TENDER_FILE_UNSAFE,
                "同一招标制品标识对应的文件校验信息不一致",
                status_code=409,
            )
        tender = TenderDocument(
            workspace_id=self.workspace_id,
            created_by_id=self.user_id,
            title=title.strip(),
            customer_profile_id=customer_profile_id,
            raw_artifact_id=artifact.id,
            source_filename=safe_filename,
            source_mime_type=mime_type,
            source_fingerprint=content_sha256,
            content_text="",
            status="uploaded",
        )
        self.session.add(tender)
        await self.session.commit()
        await self.session.refresh(tender)
        await self.session.refresh(artifact)
        return tender, artifact

    async def list_tenders(self, page: int, page_size: int) -> tuple[list[TenderDocument], int]:
        filters = self._filters(TenderDocument)
        rows = await self.session.scalars(
            select(TenderDocument)
            .where(*filters)
            .order_by(TenderDocument.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        total = await self.session.scalar(
            select(func.count()).select_from(TenderDocument).where(*filters)
        )
        return list(rows), int(total or 0)

    async def get_tender(self, tender_id: uuid.UUID) -> TenderDocument:
        return await self._get(TenderDocument, tender_id)

    async def queue_parse(
        self, tender_id: uuid.UUID, raw_artifact_id: uuid.UUID, *, reparse: bool = False
    ) -> WorkflowTask:
        tender = await self.get_tender(tender_id)
        artifact = await self._get(RawArtifact, raw_artifact_id)
        if not artifact.storage_uri:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "原始制品尚未持久化，不能排队解析",
                status_code=409,
            )
        task = await self.session.scalar(
            select(WorkflowTask)
            .where(
                WorkflowTask.kind == "tender_parse",
                WorkflowTask.target_id == tender_id,
                *self._filters(WorkflowTask),
            )
            .with_for_update()
        )
        if task is None:
            task = WorkflowTask(
                workspace_id=self.workspace_id,
                kind="tender_parse",
                target_id=tender_id,
                status=WorkflowTaskStatus.QUEUED,
                stage="queued",
                trace_id=str(uuid.uuid4()),
                payload={"raw_artifact_id": str(artifact.id)},
                attempt_count=0,
                max_attempts=3,
                available_at=datetime.now(UTC),
                deadline_at=datetime.now(UTC) + timedelta(hours=1),
            )
            self.session.add(task)
        elif task.payload.get("raw_artifact_id") != str(artifact.id):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "该招标文件已有其他制品的解析任务",
                status_code=409,
            )
        elif reparse:
            if task.status not in {WorkflowTaskStatus.COMPLETED, WorkflowTaskStatus.FAILED}:
                raise AppError(ErrorCode.VALIDATION_FAILED, "解析任务正在运行", status_code=409)
            now = datetime.now(UTC)
            task.status = WorkflowTaskStatus.QUEUED
            task.stage = "queued"
            task.payload = {"raw_artifact_id": str(artifact.id)}
            task.trace_id = str(uuid.uuid4())
            task.attempt_count = 0
            task.available_at = now
            task.deadline_at = now + timedelta(hours=1)
            task.finished_at = None
            task.error_code = None
            task.error_summary = None
            tender.status = "uploaded"
        await self.session.commit()
        await self.session.refresh(task)
        return task

    async def list_requirements(self, tender_id: uuid.UUID) -> list[TenderRequirement]:
        await self.get_tender(tender_id)
        return list(
            await self.session.scalars(
                select(TenderRequirement)
                .where(TenderRequirement.tender_id == tender_id, *self._filters(TenderRequirement))
                .order_by(TenderRequirement.sequence)
            )
        )

    async def update_requirement(self, tender_id, requirement_id, expected_version, **changes):
        row = await self._locked_requirement(tender_id, requirement_id)
        self._check_requirement_version(row, expected_version)
        await self._ensure_requirement_snapshot(row)
        for field, value in changes.items():
            if (
                field
                in {
                    "requirement_text",
                    "category",
                    "mandatory",
                    "constraints",
                    "metrics",
                    "ambiguities",
                }
                and value is None
            ):
                raise AppError(ErrorCode.VALIDATION_FAILED, "要求必填字段不能为空", status_code=422)
            setattr(row, field, value)
        row.status = TenderRequirementStatus.EDITED
        row.version += 1
        await self._snapshot_requirement(row, "edited")
        await self.session.commit()
        await self.session.refresh(row)
        return row

    async def confirm_requirement(self, tender_id, requirement_id, expected_version):
        await self._require_parse_coverage(await self.get_tender(tender_id))
        row = await self._locked_requirement(tender_id, requirement_id)
        self._check_requirement_version(row, expected_version)
        await self._ensure_requirement_snapshot(row)
        row.status = TenderRequirementStatus.CONFIRMED
        row.confirmed_by_id = self.user_id
        row.confirmed_at = datetime.now(UTC)
        row.version += 1
        await self._snapshot_requirement(row, "confirmed")
        await self.session.commit()
        await self.session.refresh(row)
        return row

    async def delete_requirement(self, tender_id, requirement_id, expected_version):
        row = await self._locked_requirement(tender_id, requirement_id)
        self._check_requirement_version(row, expected_version)
        await self._ensure_requirement_unused([row.id])
        await self._ensure_requirement_snapshot(row)
        row.is_deleted = True
        row.version += 1
        await self._snapshot_requirement(row, "deleted")
        await self.session.commit()

    async def merge_requirements(
        self, tender_id, requirement_ids, expected_versions, requirement_text
    ):
        ids = list(dict.fromkeys(requirement_ids))
        if len(ids) < 2:
            raise AppError(ErrorCode.VALIDATION_FAILED, "至少选择两条不同要求", status_code=422)
        rows = list(
            await self.session.scalars(
                select(TenderRequirement)
                .where(
                    TenderRequirement.id.in_(ids),
                    TenderRequirement.tender_id == tender_id,
                    *self._filters(TenderRequirement),
                )
                .order_by(TenderRequirement.sequence)
                .with_for_update()
            )
        )
        if len(rows) != len(ids):
            raise AppError(ErrorCode.VALIDATION_FAILED, "要求不存在或跨工作区", status_code=404)
        await self._ensure_requirement_unused(ids)
        for row in rows:
            self._check_requirement_version(row, expected_versions.get(str(row.id), 0))
            await self._ensure_requirement_snapshot(row)
        primary = rows[0]
        primary.requirement_text = requirement_text
        primary.constraints = {
            **primary.constraints,
            "merged_requirement_ids": [str(item.id) for item in rows],
            "merged_source_locations": [item.source_location for item in rows[1:]],
        }
        primary.status = TenderRequirementStatus.EDITED
        primary.version += 1
        await self._snapshot_requirement(primary, "merged")
        for row in rows[1:]:
            row.status = TenderRequirementStatus.SUPERSEDED
            row.is_deleted = True
            row.version += 1
            await self._snapshot_requirement(row, "superseded")
        await self.session.commit()
        await self.session.refresh(primary)
        return primary

    async def split_requirement(self, tender_id, requirement_id, expected_version, items):
        parent = await self._locked_requirement(tender_id, requirement_id)
        self._check_requirement_version(parent, expected_version)
        await self._ensure_requirement_unused([parent.id])
        await self._ensure_requirement_snapshot(parent)
        sequence = (
            int(
                await self.session.scalar(
                    select(func.max(TenderRequirement.sequence)).where(
                        TenderRequirement.tender_id == tender_id,
                        TenderRequirement.workspace_id == self.workspace_id,
                    )
                )
                or 0
            )
            + 1
        )
        created = []
        for item in items:
            row = TenderRequirement(
                workspace_id=self.workspace_id,
                tender_id=tender_id,
                parse_version_id=parent.parse_version_id,
                sequence=sequence,
                version=1,
                requirement_text=item.requirement_text,
                category=item.category or parent.category,
                mandatory=parent.mandatory if item.mandatory is None else item.mandatory,
                acceptance_condition=(
                    parent.acceptance_condition
                    if item.acceptance_condition is None
                    else item.acceptance_condition
                ),
                constraints={**parent.constraints, "split_from_requirement_id": str(parent.id)},
                metrics=list(parent.metrics) if item.metrics is None else item.metrics,
                ambiguities=(
                    list(parent.ambiguities) if item.ambiguities is None else item.ambiguities
                ),
                recommended_action=(
                    parent.recommended_action
                    if item.recommended_action is None
                    else item.recommended_action
                ),
                source_location=deepcopy(parent.source_location),
                status=TenderRequirementStatus.EDITED,
            )
            self.session.add(row)
            await self.session.flush()
            await self._snapshot_requirement(row, "created")
            created.append(row)
            sequence += 1
        parent.status = TenderRequirementStatus.SUPERSEDED
        parent.is_deleted = True
        parent.version += 1
        await self._snapshot_requirement(parent, "split")
        await self.session.commit()
        return created

    async def _locked_requirement(self, tender_id, requirement_id):
        await self.get_tender(tender_id)
        row = await self.session.scalar(
            select(TenderRequirement)
            .where(
                TenderRequirement.id == requirement_id,
                TenderRequirement.tender_id == tender_id,
                *self._filters(TenderRequirement),
            )
            .with_for_update()
        )
        if row is None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "招标要求不存在", status_code=404)
        return row

    @staticmethod
    def _check_requirement_version(row, expected):
        if row.version != expected:
            raise AppError(
                ErrorCode.RESPONSE_VERSION_CONFLICT,
                "招标要求版本已更新",
                status_code=409,
            )

    async def _ensure_requirement_snapshot(self, row):
        existing = await self.session.scalar(
            select(TenderRequirementVersion.id).where(
                TenderRequirementVersion.requirement_id == row.id,
                TenderRequirementVersion.version == row.version,
                *self._filters(TenderRequirementVersion),
            )
        )
        if existing is None:
            await self._snapshot_requirement(row, "created")

    async def _snapshot_requirement(self, row, change_type):
        self.session.add(
            TenderRequirementVersion(
                workspace_id=self.workspace_id,
                requirement_id=row.id,
                version=row.version,
                changed_by_id=self.user_id,
                change_type=change_type,
                requirement_snapshot={
                    "requirement_text": row.requirement_text,
                    "category": row.category,
                    "mandatory": row.mandatory,
                    "acceptance_condition": row.acceptance_condition,
                    "constraints": row.constraints,
                    "metrics": row.metrics,
                    "ambiguities": row.ambiguities,
                    "recommended_action": row.recommended_action,
                    "status": row.status.value,
                },
                source_location=dict(row.source_location),
            )
        )

    async def _ensure_requirement_unused(self, ids):
        used = await self.session.scalar(
            select(ResponseMatrixItem.id)
            .where(ResponseMatrixItem.requirement_id.in_(ids), *self._filters(ResponseMatrixItem))
            .limit(1)
        )
        if used:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "要求已被响应矩阵引用，不能重组或删除",
                status_code=409,
            )

    def _coverage(self, parsed) -> dict:
        data = (parsed.document_ir or {}) if parsed is not None else {}
        pages = data.get("unreadable_pages", [])
        total = data.get("page_count")
        status = "unknown"
        if total:
            status = "unreadable" if len(pages) == total else "partial" if pages else "complete"
        acknowledgment = (parsed.resource_usage or {}).get("coverage_ack") if parsed else None
        return {
            "parse_version_id": str(parsed.id) if parsed else None,
            "unreadable_pages": pages,
            "page_count": total,
            "coverage_status": status,
            "acknowledged": bool(acknowledgment),
        }

    async def _latest_parse(self, tender_id, *, lock: bool = False):
        statement = (
            select(TenderParseVersion)
            .where(
                TenderParseVersion.tender_id == tender_id,
                TenderParseVersion.workspace_id == self.workspace_id,
                TenderParseVersion.is_deleted.is_(False),
                TenderParseVersion.status == TenderParseStatus.PARSED,
            )
            .order_by(TenderParseVersion.version.desc())
            .limit(1)
        )
        return await self.session.scalar(statement.with_for_update() if lock else statement)

    async def parse_coverage(self, tender) -> dict | None:
        if tender.source_mime_type != "application/pdf":
            return None
        return self._coverage(await self._latest_parse(tender.id))

    async def acknowledge_parse_coverage(self, tender_id, parse_version_id) -> dict:
        tender = await self.get_tender(tender_id)
        parsed = await self._latest_parse(tender_id, lock=True)
        coverage = self._coverage(parsed)
        if (
            tender.status != "ready"
            or parsed is None
            or parsed.id != parse_version_id
            or coverage["coverage_status"] != "partial"
        ):
            raise AppError(ErrorCode.VALIDATION_FAILED, "解析版本不可确认，请刷新", status_code=409)
        parsed.resource_usage = {
            **(parsed.resource_usage or {}),
            "coverage_ack": {
                "actor_id": str(self.user_id),
                "acknowledged_at": datetime.now(UTC).isoformat(),
                "reviewed_pages": coverage["unreadable_pages"],
            },
        }
        coverage["acknowledged"] = True
        await self.session.commit()
        return coverage

    async def _require_parse_coverage(self, tender) -> None:
        if getattr(tender, "source_mime_type", None) != "application/pdf":
            return
        coverage = self._coverage(await self._latest_parse(tender.id, lock=True))
        if tender.status != "ready" or (
            coverage["coverage_status"] != "complete"
            and not (coverage["coverage_status"] == "partial" and coverage["acknowledged"])
        ):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "请确认 PDF 未读页或重新解析后再继续",
                status_code=409,
            )

    async def breakdown_requirements(self, tender_id: uuid.UUID) -> list[TenderRequirement]:
        await self.get_tender(tender_id)
        parsed = await self._latest_parse(tender_id)
        if parsed is None or not parsed.document_ir:
            raise AppError(
                ErrorCode.TENDER_REQUIREMENT_EMPTY,
                "没有成功的文档解析版本",
                status_code=409,
            )
        existing = await self.list_requirements(tender_id)
        for row in existing:
            row.is_deleted = True
        next_sequence = (
            int(
                await self.session.scalar(
                    select(func.max(TenderRequirement.sequence)).where(
                        TenderRequirement.tender_id == tender_id,
                        TenderRequirement.workspace_id == self.workspace_id,
                    )
                )
                or 0
            )
            + 1
        )
        created = []
        for node in parsed.document_ir.get("nodes", []):
            candidate = extract_requirement_candidate(node)
            if candidate is None:
                continue
            original_location = deepcopy(node.get("location"))
            row = TenderRequirement(
                workspace_id=self.workspace_id,
                tender_id=tender_id,
                parse_version_id=parsed.id,
                sequence=next_sequence,
                version=1,
                requirement_text=candidate.requirement_text,
                category=candidate.category,
                mandatory=candidate.is_mandatory,
                acceptance_condition=candidate.acceptance_condition,
                constraints={},
                metrics=candidate.metrics,
                ambiguities=candidate.ambiguities,
                recommended_action=candidate.recommended_action,
                source_location=candidate.source_location,
                status=TenderRequirementStatus.AI_DRAFT,
            )
            if row.source_location != original_location:
                raise AppError(
                    ErrorCode.EVIDENCE_LOCATION_INVALID,
                    "Requirement extraction changed DocumentLocation",
                    status_code=500,
                )
            self.session.add(row)
            created.append(row)
            next_sequence += 1
        if not created:
            raise AppError(ErrorCode.TENDER_REQUIREMENT_EMPTY, "未拆解出有效要求", status_code=422)
        await self.session.commit()
        return created

    async def create_matrix(
        self,
        tender_id: uuid.UUID,
        experience_ids: list[uuid.UUID],
        capability_ids: list[uuid.UUID],
        intelligence_snapshot_id: uuid.UUID | None,
        *,
        embedding_provider=None,
        ai_engine=None,
        evaluation_mode: bool = False,
        evaluation_requirement_ids: set[uuid.UUID] | None = None,
    ) -> ResponseMatrix:
        await self._require_parse_coverage(await self.get_tender(tender_id))
        requirements = await self.list_requirements(tender_id)
        total = len(requirements)
        evaluation_mode = evaluation_mode or settings.phase2_eval_mode
        if evaluation_requirement_ids is not None:
            if (
                not evaluation_mode
                or not 1 <= len(evaluation_requirement_ids) <= 20
                or not evaluation_requirement_ids <= {row.id for row in requirements}
            ):
                raise AppError(
                    ErrorCode.VALIDATION_FAILED, "无效的隔离评测条款范围", status_code=422
                )
            requirements = [row for row in requirements if row.id in evaluation_requirement_ids]
        if evaluation_mode:
            selected_ids = {row.id for row in sorted(requirements, key=_technical_priority)[:20]}
            requirements = [row for row in requirements if row.id in selected_ids]
        evidence = await self._load_internal_evidence(experience_ids, capability_ids)
        intelligence = None
        if intelligence_snapshot_id:
            intelligence = await self._get(IntelligenceSnapshot, intelligence_snapshot_id)
        snapshot = {
            "captured_at": datetime.now(UTC).isoformat(),
            "internal_evidence": evidence,
            "external_intelligence_snapshot_id": str(intelligence.id) if intelligence else None,
            "boundary": (
                "external intelligence is context only and cannot prove enterprise capability"
            ),
        }
        matrix = ResponseMatrix(
            workspace_id=self.workspace_id,
            tender_id=tender_id,
            created_by_id=self.user_id,
            version=1,
            status="draft",
            evidence_snapshot=snapshot,
        )
        self.session.add(matrix)
        await self.session.flush()
        budget = TokenBudget()
        token = ACTIVE_TOKEN_BUDGET.set(budget)
        try:
            clauses = [
                MatrixClause(row.id, row.requirement_text, row.version) for row in requirements
            ]
            bind = getattr(self.session, "bind", None)
            factory = create_session_factory(bind) if isinstance(bind, AsyncEngine) else None
            concurrency = settings.matrix_verify_concurrency if factory is not None else 1
            results, stopped = await self._verify_matrix_clauses(
                clauses, evidence, embedding_provider, ai_engine, factory, concurrency
            )
        finally:
            ACTIVE_TOKEN_BUDGET.reset(token)
        stop_reason = ErrorCode.TOKEN_BUDGET_EXCEEDED.value if stopped else None
        if stopped:
            matrix.status = "budget_exceeded"
        external_links = (
            [{"snapshot_id": str(intelligence.id), "boundary": "external_context_only"}]
            if intelligence
            else []
        )
        for clause in clauses:
            if clause.id not in results:
                continue
            verification, matched = results[clause.id]
            status = {
                "supported": ResponseEvidenceStatus.SUPPORTED,
                "insufficient": ResponseEvidenceStatus.PARTIALLY_SUPPORTED,
                "conflicting": ResponseEvidenceStatus.CONFLICTED,
                "no_evidence": ResponseEvidenceStatus.MISSING_EVIDENCE,
            }[verification.state]
            if verification.state == "supported":
                response = "内部原文支持已核验要求，正式承诺仍需审核。"
                risks, risk_flags = [], []
            else:
                response = "当前证据不足，暂不作能力承诺。请核对要求和来源。"
                risks = [response]
                risk_flags = [
                    "missing_evidence"
                    if verification.state == "no_evidence"
                    else verification.state
                ]
            self.session.add(
                ResponseMatrixItem(
                    workspace_id=self.workspace_id,
                    matrix_id=matrix.id,
                    requirement_id=clause.id,
                    response_text=response,
                    ai_draft=response,
                    current_answer=response,
                    evidence_status=status,
                    verification=verification.model_dump(mode="json"),
                    evidence_refs=matched,
                    risks=risks,
                    internal_exp_links=[
                        _evidence_link(row) for row in matched if row["type"] == "experience"
                    ],
                    internal_cap_links=[
                        _evidence_link(row) for row in matched if row["type"] == "capability"
                    ],
                    external_ctx_links=external_links,
                    risk_flags=risk_flags,
                    review_status="pending",
                    version=1,
                )
            )
        matrix.evidence_snapshot = {
            **snapshot,
            "resource_usage": budget.resource_usage(),
            "processing": {
                "total": total,
                "selected": len(requirements),
                "processed": len(results),
                "evaluation_mode": evaluation_mode,
                "stop_reason": stop_reason,
            },
        }
        await self.session.commit()
        await self.session.refresh(matrix)
        return matrix

    async def _verify_matrix_clauses(
        self, clauses, evidence, embedding_provider, ai_engine, factory, concurrency
    ):
        remaining = iter(clauses)
        results = {}
        stopped = False
        budget = ACTIVE_TOKEN_BUDGET.get()

        async def worker():
            nonlocal stopped
            while not stopped and not (budget and budget.exhausted):
                clause = next(remaining, None)
                if clause is None:
                    return
                try:
                    if factory is None:
                        matched, sources = await self._matrix_inputs(
                            clause.text, evidence, embedding_provider
                        )
                    else:
                        async with factory() as reader:
                            service = TenderService(reader, self.workspace_id, self.user_id)
                            matched, sources = await service._matrix_inputs(
                                clause.text, evidence, embedding_provider
                            )
                    verification = verify_requirement(clause.text, clause.version, sources)
                    if ai_engine is not None and verification.state != "no_evidence":
                        points = qualitative_points(clause.text)
                        if points and hasattr(ai_engine, "verify_matrix_capabilities"):
                            verification = await verify_qualitative_with_model(
                                ai_engine, verification, sources, points
                            )
                        elif verification.evidence:
                            verification = await verify_with_model(ai_engine, verification)
                    results[clause.id] = (verification, matched)
                except BudgetExceededError:
                    stopped = True

        async with asyncio.TaskGroup() as workers:
            for _ in range(min(concurrency, len(clauses))):
                workers.create_task(worker())
        return results, stopped or bool(budget and budget.exhausted)

    async def _matrix_inputs(self, text, evidence, embedding_provider):
        if is_administrative_clause(text):
            return [], []
        automatic = await RetrievalService(self.session, self.workspace_id).matrix_candidates(
            text, embedding_provider
        )
        explicit = self._match_evidence(text, evidence)
        matched = list({(row["type"], row["id"]): row for row in [*automatic, *explicit]}.values())
        sources = await self._sources_for_candidates(matched)
        return matched, [
            (
                row,
                MatrixSource(source.id, source.content, source.content_version) if source else None,
            )
            for row, source in sources
        ]

    async def _sources_for_candidates(
        self, candidates: list[dict]
    ) -> list[tuple[dict, Source | None]]:
        if not candidates:
            return []
        sources = {
            str(source.id): source
            for source in await self.session.scalars(
                select(Source).where(
                    Source.id.in_({uuid.UUID(row["source_id"]) for row in candidates}),
                    *self._filters(Source),
                    Source.status == SourceStatus.COMPLETED,
                    Source.freshness_status == SourceFreshness.CURRENT,
                )
            )
        }
        result = []
        for row in candidates:
            source = sources.get(row["source_id"])
            version = row.get("reviewed_source_version")
            if version is None:
                version = (row.get("source_snapshot") or {}).get("reviewed_version")
            current = source if source and str(source.content_version) == str(version) else None
            result.append((row, current))
        return result

    async def get_matrix(
        self, matrix_id: uuid.UUID
    ) -> tuple[ResponseMatrix, list[ResponseMatrixItem]]:
        matrix = await self._get(ResponseMatrix, matrix_id)
        items = list(
            await self.session.scalars(
                select(ResponseMatrixItem)
                .join(TenderRequirement, TenderRequirement.id == ResponseMatrixItem.requirement_id)
                .where(
                    ResponseMatrixItem.matrix_id == matrix_id, *self._filters(ResponseMatrixItem)
                )
                .order_by(
                    TenderRequirement.sequence, ResponseMatrixItem.created_at, ResponseMatrixItem.id
                )
            )
        )
        return matrix, items

    async def list_matrix_items(
        self,
        matrix_id: uuid.UUID,
        *,
        category: str | None = None,
        evidence_status: str | None = None,
        review_status: str | None = None,
        risk_flag: str | None = None,
    ) -> tuple[ResponseMatrix, list[tuple[ResponseMatrixItem, TenderRequirement]]]:
        matrix = await self._get(ResponseMatrix, matrix_id)
        filters = [
            ResponseMatrixItem.matrix_id == matrix_id,
            *self._filters(ResponseMatrixItem),
            TenderRequirement.workspace_id == self.workspace_id,
            TenderRequirement.is_deleted.is_(False),
        ]
        if category is not None:
            filters.append(TenderRequirement.category == category)
        if evidence_status is not None:
            filters.append(ResponseMatrixItem.evidence_status == evidence_status)
        if review_status is not None:
            filters.append(ResponseMatrixItem.review_status == review_status)
        if risk_flag is not None:
            filters.append(ResponseMatrixItem.risk_flags.contains([risk_flag]))
        rows = list(
            (
                await self.session.execute(
                    select(ResponseMatrixItem, TenderRequirement)
                    .join(
                        TenderRequirement,
                        TenderRequirement.id == ResponseMatrixItem.requirement_id,
                    )
                    .where(*filters)
                    .order_by(TenderRequirement.sequence, ResponseMatrixItem.created_at)
                )
            ).all()
        )
        return matrix, rows

    async def list_matrices(
        self, tender_id: uuid.UUID, page: int, page_size: int
    ) -> tuple[list[tuple[ResponseMatrix, int]], int]:
        await self.get_tender(tender_id)
        matrix_filters = (
            ResponseMatrix.tender_id == tender_id,
            *self._filters(ResponseMatrix),
        )
        item_count = func.count(ResponseMatrixItem.id).label("item_count")
        rows = list(
            (
                await self.session.execute(
                    select(ResponseMatrix, item_count)
                    .outerjoin(
                        ResponseMatrixItem,
                        (ResponseMatrixItem.matrix_id == ResponseMatrix.id)
                        & (ResponseMatrixItem.workspace_id == self.workspace_id)
                        & ResponseMatrixItem.is_deleted.is_(False),
                    )
                    .where(*matrix_filters)
                    .group_by(ResponseMatrix.id)
                    .order_by(ResponseMatrix.created_at.desc())
                    .offset((page - 1) * page_size)
                    .limit(page_size)
                )
            ).all()
        )
        total = await self.session.scalar(
            select(func.count()).select_from(ResponseMatrix).where(*matrix_filters)
        )
        return [(matrix, int(count)) for matrix, count in rows], int(total or 0)

    async def update_item(
        self,
        matrix_id: uuid.UUID,
        item_id: uuid.UUID,
        response_text: str | None,
        risks: list[str] | None,
        expected_version: int,
    ) -> ResponseMatrixItem:
        await self._get(ResponseMatrix, matrix_id)
        item = await self._locked_item(item_id)
        if item.matrix_id != matrix_id:
            raise AppError(ErrorCode.VALIDATION_FAILED, "响应项不属于该矩阵", status_code=409)
        self._check_version(item, expected_version)
        await self._snapshot_item(item, "edited")
        if response_text is not None:
            item.response_text = response_text
            item.current_answer = response_text
        if risks is not None:
            item.risks = risks
        item.review_status = "pending"
        item.reviewer_id = None
        item.review_note = None
        item.approved_at = None
        item.version += 1
        await self.session.commit()
        await self.session.refresh(item)
        return item

    async def review_item(
        self,
        matrix_id: uuid.UUID,
        item_id: uuid.UUID,
        action: str,
        note: str | None,
        expected_version: int,
        current_answer: str | None,
    ) -> ResponseMatrixItem:
        await self._get(ResponseMatrix, matrix_id)
        item = await self._locked_item(item_id)
        if item.matrix_id != matrix_id:
            raise AppError(ErrorCode.VALIDATION_FAILED, "响应项不属于该矩阵", status_code=409)
        self._check_version(item, expected_version)
        self._validate_review_action(item, action, current_answer)
        await self._validate_current_approval(item, action, current_answer)
        await self._snapshot_item(item, action)
        if current_answer is not None:
            item.current_answer = current_answer
            item.response_text = current_answer
        item.review_status = {
            "approve": "approved",
            "edit_and_approve": "approved",
            "reject": "rejected",
            "needs_evidence": "needs_evidence",
        }[action]
        item.reviewer_id = self.user_id
        item.review_note = note
        item.approved_at = datetime.now(UTC) if item.review_status == "approved" else None
        item.version += 1
        await self.session.commit()
        await self.session.refresh(item)
        return item

    async def batch_review_items(
        self,
        matrix_id: uuid.UUID,
        item_ids: list[uuid.UUID],
        action: str,
        expected_versions: dict[str, int],
        note: str | None,
    ) -> list[ResponseMatrixItem]:
        await self._get(ResponseMatrix, matrix_id)
        unique_ids = sorted(set(item_ids), key=str)
        if len(unique_ids) != len(item_ids):
            raise AppError(ErrorCode.VALIDATION_FAILED, "响应项不能重复", status_code=422)
        if set(expected_versions) != {str(item_id) for item_id in unique_ids}:
            raise AppError(ErrorCode.VALIDATION_FAILED, "批量版本映射不完整", status_code=422)
        items = list(
            await self.session.scalars(
                select(ResponseMatrixItem)
                .where(
                    ResponseMatrixItem.id.in_(unique_ids),
                    *self._filters(ResponseMatrixItem),
                )
                .order_by(ResponseMatrixItem.id)
                .with_for_update()
            )
        )
        if len(items) != len(unique_ids) or any(item.matrix_id != matrix_id for item in items):
            raise AppError(
                ErrorCode.VALIDATION_FAILED, "响应项不存在或不属于该矩阵", status_code=404
            )
        try:
            for item in items:
                self._check_version(item, expected_versions[str(item.id)])
                self._validate_review_action(item, action, None)
                await self._validate_current_approval(item, action, None)
        except AppError:
            await self.session.rollback()
            raise
        now = datetime.now(UTC)
        for item in items:
            await self._snapshot_item(item, f"batch_{action}")
            item.review_status = {
                "approve": "approved",
                "reject": "rejected",
                "needs_evidence": "needs_evidence",
            }[action]
            item.reviewer_id = self.user_id
            item.review_note = note
            item.approved_at = now if item.review_status == "approved" else None
            item.version += 1
        await self.session.commit()
        for item in items:
            await self.session.refresh(item)
        return items

    async def list_item_versions(
        self, matrix_id: uuid.UUID, item_id: uuid.UUID
    ) -> list[ResponseMatrixItemVersion]:
        await self._get(ResponseMatrix, matrix_id)
        item = await self._locked_item(item_id)
        if item.matrix_id != matrix_id:
            raise AppError(ErrorCode.VALIDATION_FAILED, "响应项不属于该矩阵", status_code=409)
        return list(
            await self.session.scalars(
                select(ResponseMatrixItemVersion)
                .where(
                    ResponseMatrixItemVersion.response_item_id == item_id,
                    *self._filters(ResponseMatrixItemVersion),
                )
                .order_by(ResponseMatrixItemVersion.version.desc())
            )
        )

    async def _locked_item(self, item_id: uuid.UUID) -> ResponseMatrixItem:
        item = await self.session.scalar(
            select(ResponseMatrixItem)
            .where(ResponseMatrixItem.id == item_id, *self._filters(ResponseMatrixItem))
            .with_for_update()
        )
        if item is None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "资源不存在", status_code=404)
        return item

    async def _snapshot_item(self, item: ResponseMatrixItem, change_type: str) -> None:
        self.session.add(
            ResponseMatrixItemVersion(
                workspace_id=self.workspace_id,
                response_item_id=item.id,
                version=item.version,
                changed_by_id=self.user_id,
                change_type=change_type,
                item_snapshot={
                    "response_text": item.response_text,
                    "ai_draft": item.ai_draft,
                    "current_answer": item.current_answer,
                    "evidence_status": item.evidence_status.value,
                    "verification": getattr(item, "verification", None),
                    "evidence_refs": item.evidence_refs,
                    "risks": item.risks,
                    "internal_exp_links": item.internal_exp_links,
                    "internal_cap_links": item.internal_cap_links,
                    "external_ctx_links": item.external_ctx_links,
                    "risk_flags": item.risk_flags,
                    "review_status": item.review_status,
                    "reviewer_id": str(item.reviewer_id) if item.reviewer_id else None,
                    "review_note": item.review_note,
                    "approved_at": item.approved_at.isoformat() if item.approved_at else None,
                },
            )
        )

    @staticmethod
    def _check_version(item: ResponseMatrixItem, expected: int) -> None:
        if item.version != expected:
            raise AppError(ErrorCode.RESPONSE_VERSION_CONFLICT, "响应项版本已更新", status_code=409)

    @staticmethod
    def _validate_review_action(
        item: ResponseMatrixItem, action: str, current_answer: str | None
    ) -> None:
        if action == "edit_and_approve" and not current_answer:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "编辑后接受必须提供响应正文",
                status_code=422,
            )
        if action in {"approve", "edit_and_approve"} and (
            (getattr(item, "verification", None) or {}).get("state") != "supported"
            or "missing_evidence" in item.risk_flags
        ):
            raise AppError(
                ErrorCode.RESPONSE_EVIDENCE_INVALID,
                "无企业依据的响应项不能审核为可承诺",
                status_code=409,
            )

    async def _validate_current_approval(self, item, action, current_answer) -> None:
        if action not in {"approve", "edit_and_approve"}:
            return
        origins = await current_matrix_origins(
            self.session, self.workspace_id, item.matrix_id, review_item_id=item.id
        )
        answer = current_answer if current_answer is not None else item.current_answer
        if not origins or (
            re.search(r"[0-9]", answer or "")
            and not any(answer.strip() == origin["slice"]["quote"] for origin in origins)
        ):
            raise AppError(
                ErrorCode.RESPONSE_EVIDENCE_INVALID,
                "核验依据已失效，或答复中的指标与原文未逐字匹配",
                status_code=409,
            )

    async def _load_internal_evidence(
        self, experience_ids: list[uuid.UUID], capability_ids: list[uuid.UUID]
    ) -> list[dict]:
        evidence: list[dict] = []
        pairs = (
            (Experience, "experience", experience_ids),
            (Capability, "capability", capability_ids),
        )
        for model, kind, ids in pairs:
            if not ids:
                continue
            rows = list(
                await self.session.scalars(
                    select(model)
                    .join(Source, model.source_id == Source.id)
                    .where(
                        model.workspace_id == self.workspace_id,
                        model.id.in_(list(dict.fromkeys(ids))),
                        model.is_deleted.is_(False),
                        model.review_status == ReviewStatus.VERIFIED,
                        model.embedding_ready.is_(True),
                        Source.workspace_id == self.workspace_id,
                        Source.is_deleted.is_(False),
                        Source.status == SourceStatus.COMPLETED,
                        Source.freshness_status == SourceFreshness.CURRENT,
                        model.source_version_at_review == Source.content_version,
                    )
                )
            )
            if len(rows) != len(set(ids)):
                raise AppError(
                    ErrorCode.RESPONSE_EVIDENCE_INVALID,
                    f"{kind} 包含未校验、已失效或跨工作区资产",
                    status_code=409,
                )
            for row in rows:
                source = await self.session.scalar(select(Source).where(Source.id == row.source_id))
                evidence.append(
                    {
                        "type": kind,
                        "id": str(row.id),
                        "source_id": str(row.source_id),
                        "data": row.data,
                        "match_reasons": ["explicitly_selected_evidence"],
                        "source_snapshot": {
                            "source_id": str(source.id),
                            "title": source.title,
                            "version": source.content_version,
                            "content_version": source.content_version,
                            "reviewed_version": row.source_version_at_review,
                            "review_status": row.review_status.value,
                            "freshness": source.freshness_status.value,
                            "import_scope": "workspace_shared",
                            "available": True,
                            "imported_by_id": str(source.imported_by_id),
                            "source_created_at": source.created_at.isoformat()
                            if source.created_at
                            else None,
                            "source_updated_at": source.source_updated_at.isoformat()
                            if source.source_updated_at
                            else None,
                            "captured_at": datetime.now(UTC).isoformat(),
                        },
                    }
                )
        return evidence

    @staticmethod
    def _match_evidence(requirement: str, evidence: list[dict]) -> list[dict]:
        requirement_tokens = _tokens(requirement)
        scored = []
        for row in evidence:
            overlap = requirement_tokens & _tokens(json.dumps(row["data"], ensure_ascii=False))
            if overlap:
                scored.append((len(overlap), row))
        return [row for _, row in sorted(scored, key=lambda item: item[0], reverse=True)[:5]]
