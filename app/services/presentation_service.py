import copy
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, ErrorCode
from app.db.models import (
    ClaimEvidenceLink,
    ClaimRecord,
    EvidenceRecord,
    ExportArtifact,
    ExportStatus,
    HtmlArtifact,
    PresentationInputSnapshot,
    PresentationRun,
    PresentationStatus,
    ReferenceDeck,
    ReferenceDeckStatus,
    ResearchTask,
    ResearchTaskStatus,
    SolutionRun,
    Source,
    SourceFreshness,
    SourceStatus,
    StyleProfile,
    StyleProfileStatus,
    StyleTemplateStatus,
    StyleTemplateVersion,
    TrustAction,
    TrustDecisionRecord,
    WorkflowTask,
    WorkflowTaskStatus,
)
from app.schemas.presentations import (
    CreateInteractivePresentationRequest,
    CreatePresentationRequest,
    CreateReferenceDeckRequest,
    ExportPresentationRequest,
    GenerateStyleProfileRequest,
    RegeneratePresentationRequest,
    UpdatePresentationBlockRequest,
    UpdateStyleProfileRequest,
)
from app.services.evidence_source_eligibility import (
    current_evidence_source_conditions,
    evidence_source_is_current,
)


class PresentationService:
    def __init__(
        self,
        session: AsyncSession,
        workspace_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> None:
        self.session = session
        self.workspace_id = workspace_id
        self.user_id = user_id

    async def create_reference(self, payload: CreateReferenceDeckRequest) -> ReferenceDeck:
        existing = await self.session.scalar(
            select(ReferenceDeck)
            .where(
                ReferenceDeck.workspace_id == self.workspace_id,
                ReferenceDeck.file_hash == payload.file_hash.lower(),
                ReferenceDeck.is_deleted.is_(False),
            )
            .order_by(ReferenceDeck.version.desc())
            .limit(1)
        )
        if existing is not None:
            return existing
        deck = ReferenceDeck(
            workspace_id=self.workspace_id,
            created_by_id=self.user_id,
            file_id=payload.file_id,
            title=payload.title,
            source_url=payload.source_url,
            storage_key=payload.storage_key,
            file_hash=payload.file_hash.lower(),
            version=1,
            mime_type=payload.mime_type,
            size_bytes=payload.size_bytes,
            status=ReferenceDeckStatus.UPLOADED,
            security_report={},
        )
        self.session.add(deck)
        await self.session.flush()
        self.session.add(self._task("reference_parse", deck.id))
        await self.session.commit()
        return deck

    async def get_reference(self, deck_id: uuid.UUID) -> ReferenceDeck:
        deck = await self._get(ReferenceDeck, deck_id, "参考稿不存在")
        return deck

    async def generate_style(self, payload: GenerateStyleProfileRequest) -> StyleProfile:
        decks = list(
            (
                await self.session.scalars(
                    select(ReferenceDeck).where(
                        ReferenceDeck.workspace_id == self.workspace_id,
                        ReferenceDeck.id.in_(payload.reference_deck_ids),
                        ReferenceDeck.is_deleted.is_(False),
                    )
                )
            ).all()
        )
        if len(decks) != len(set(payload.reference_deck_ids)):
            raise AppError(ErrorCode.VALIDATION_FAILED, "部分参考稿不存在", status_code=404)
        if any(item.status != ReferenceDeckStatus.PARSED for item in decks):
            raise AppError(ErrorCode.VALIDATION_FAILED, "参考稿尚未安全解析完成", status_code=409)
        profile = StyleProfile(
            workspace_id=self.workspace_id,
            created_by_id=self.user_id,
            name=payload.name,
            version=1,
            reference_versions=[
                {"deck_id": str(item.id), "version": item.version, "file_hash": item.file_hash}
                for item in decks
            ],
            status=StyleProfileStatus.DRAFT,
            visual_json={},
            narrative_json={},
            conflict_notes=[],
        )
        self.session.add(profile)
        await self.session.flush()
        self.session.add(self._task("style_profile", profile.id))
        await self.session.commit()
        return profile

    async def get_style(self, profile_id: uuid.UUID) -> StyleProfile:
        return await self._get(StyleProfile, profile_id, "风格画像不存在")

    async def update_style(
        self, profile_id: uuid.UUID, payload: UpdateStyleProfileRequest
    ) -> StyleProfile:
        profile = await self.get_style(profile_id)
        self._require_version(profile.version, payload.expected_version)
        if profile.status != StyleProfileStatus.DRAFT:
            raise AppError(ErrorCode.VALIDATION_FAILED, "已确认风格不可直接覆盖", status_code=409)
        if payload.visual_json is not None:
            profile.visual_json = payload.visual_json
        if payload.narrative_json is not None:
            profile.narrative_json = payload.narrative_json
        if payload.conflict_resolutions:
            profile.conflict_notes = []
            profile.narrative_json = {
                **profile.narrative_json,
                "conflict_resolutions": payload.conflict_resolutions,
            }
        profile.version += 1
        await self.session.commit()
        return profile

    async def confirm_style(self, profile_id: uuid.UUID, expected_version: int) -> StyleProfile:
        profile = await self.get_style(profile_id)
        self._require_version(profile.version, expected_version)
        if not profile.visual_json or not profile.narrative_json:
            raise AppError(ErrorCode.VALIDATION_FAILED, "风格画像尚未生成完成", status_code=409)
        if profile.conflict_notes:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "仍有风格冲突需要人工确认",
                status_code=409,
                details={"conflicts": profile.conflict_notes},
            )
        await self._confirmed_template(profile)
        profile.status = StyleProfileStatus.CONFIRMED
        profile.confirmed_by_id = self.user_id
        profile.confirmed_at = datetime.now(UTC)
        await self.session.commit()
        return profile

    async def create_presentation(
        self, run_id: uuid.UUID, payload: CreatePresentationRequest
    ) -> PresentationRun:
        return await self._create_presentation(run_id, payload, render_mode="deterministic")

    async def create_interactive_presentation(
        self, run_id: uuid.UUID, payload: CreateInteractivePresentationRequest
    ) -> PresentationRun:
        profile = (
            await self.get_style(payload.style_profile_id)
            if payload.style_profile_id is not None
            else await self._create_interactive_style_profile(
                payload.visual_direction,
                payload.language,
            )
        )
        request = CreatePresentationRequest(
            style_profile_id=profile.id,
            mode=payload.mode,
            audience=payload.audience,
            output=["html"],
            language=payload.language,
        )
        return await self._create_presentation(
            run_id,
            request,
            render_mode="interactive",
            visual_direction=payload.visual_direction,
        )

    async def create_research_interactive_presentation(
        self, task_id: uuid.UUID, payload: CreateInteractivePresentationRequest
    ) -> PresentationRun:
        """Queue an interactive HTML artifact from the current research snapshot."""

        task = await self._get(ResearchTask, task_id, "Deep Research 任务不存在")
        readiness = self.research_html_readiness(task)
        if not readiness["can_generate"]:
            raise AppError(
                ErrorCode.PRESENTATION_UPSTREAM_NOT_RELEASED,
                readiness["reason"],
                status_code=409,
                details={"research_status": task.status.value, "progress": task.progress},
            )
        claims = self._research_claims(task)
        html_kind = readiness["kind"]
        profile = (
            await self.get_style(payload.style_profile_id)
            if payload.style_profile_id is not None
            else await self._create_interactive_style_profile(
                payload.visual_direction,
                payload.language,
            )
        )
        fingerprint = self._research_fingerprint(task)
        run = PresentationRun(
            workspace_id=self.workspace_id,
            solution_run_id=None,
            research_task_id=task.id,
            solution_version=None,
            style_profile_id=profile.id,
            style_version=profile.version,
            created_by_id=self.user_id,
            status=PresentationStatus.QUEUED,
            trace_id=str(uuid.uuid4()),
            mode=payload.mode,
            audience=payload.audience,
            language=payload.language,
            requested_outputs=["html"],
            locked_block_ids=[],
            version=1,
            upstream_trust_version=None,
            upstream_fingerprint=fingerprint,
        )
        self.session.add(run)
        await self.session.flush()
        self.session.add(
            PresentationInputSnapshot(
                workspace_id=self.workspace_id,
                presentation_id=run.id,
                version=1,
                schema_version="research-presentation-input-v1",
                snapshot_data={
                    "schema_version": "research-presentation-input-v1",
                    "title": f"阶段性草稿 · {task.title}" if html_kind == "draft" else task.title,
                    "research_html_kind": html_kind,
                    "research_task_id": str(task.id),
                    "research_fingerprint": fingerprint,
                    "research_question": task.question,
                    "report": task.report,
                    "audit": task.audit or {},
                    "knowledge_gaps": task.knowledge_gaps,
                    "audience": payload.audience,
                    "language": payload.language,
                    "render_mode": "interactive",
                    "visual_direction": payload.visual_direction,
                    "released_claims": claims,
                    "evidence": self._research_evidence(task),
                },
            )
        )
        await self._queue_render(run, {"operation": "initial", "source": "deep_research"})
        await self.session.commit()
        return run

    async def _create_interactive_style_profile(
        self,
        visual_direction: str,
        language: str,
    ) -> StyleProfile:
        """Create an audited system profile without requiring a PPTX reference deck."""

        profile = StyleProfile(
            workspace_id=self.workspace_id,
            created_by_id=self.user_id,
            name=f"互动 HTML · {visual_direction}"[:300],
            version=1,
            reference_versions=[],
            status=StyleProfileStatus.CONFIRMED,
            visual_json={
                "source": "user_visual_direction",
                "visual_direction": visual_direction,
                "reference_deck_required": False,
            },
            narrative_json={
                "source": "system_interactive_html",
                "language": language,
                "fact_copying_from_reference": False,
            },
            conflict_notes=[],
            confirmed_by_id=self.user_id,
            confirmed_at=datetime.now(UTC),
        )
        self.session.add(profile)
        await self.session.flush()
        return profile

    async def _create_presentation(
        self,
        run_id: uuid.UUID,
        payload: CreatePresentationRequest,
        *,
        render_mode: str,
        visual_direction: str | None = None,
    ) -> PresentationRun:
        decision = await self._latest_trust_decision(run_id)
        if decision is None or decision.action not in {TrustAction.RELEASE, TrustAction.DOWNGRADE}:
            raise AppError(
                ErrorCode.PRESENTATION_UPSTREAM_NOT_RELEASED,
                "上游方案尚未获准发布，不能生成正式演示稿",
                status_code=409,
                details={"trust_action": decision.action.value if decision else "pending"},
            )
        profile = await self.get_style(payload.style_profile_id)
        if profile.status != StyleProfileStatus.CONFIRMED:
            raise AppError(ErrorCode.VALIDATION_FAILED, "风格画像尚未人工确认", status_code=409)
        template = await self._confirmed_template(profile)
        solution_run = await self._get(SolutionRun, run_id, "方案运行不存在")
        claims = list(
            (
                await self.session.scalars(
                    select(ClaimRecord).where(
                        ClaimRecord.workspace_id == self.workspace_id,
                        ClaimRecord.solution_run_id == run_id,
                        ClaimRecord.candidate_version == solution_run.result_version,
                        ClaimRecord.released.is_(True),
                        ClaimRecord.is_deleted.is_(False),
                    )
                )
            ).all()
        )
        if not claims:
            raise AppError(
                ErrorCode.PRESENTATION_UPSTREAM_NOT_RELEASED,
                "上游方案没有可发布主张",
                status_code=409,
            )
        await self._assert_current_evidence(claims)
        run = PresentationRun(
            workspace_id=self.workspace_id,
            solution_run_id=run_id,
            solution_version=max(item.candidate_version for item in claims),
            style_profile_id=profile.id,
            style_version=profile.version,
            created_by_id=self.user_id,
            status=PresentationStatus.QUEUED,
            trace_id=str(uuid.uuid4()),
            mode=payload.mode,
            audience=payload.audience,
            language=payload.language,
            requested_outputs=payload.output,
            locked_block_ids=[],
            version=1,
            upstream_trust_version=decision.version,
        )
        self.session.add(run)
        await self.session.flush()
        snapshot = await self._build_input_snapshot(
            run,
            claims,
            profile,
            template,
            render_mode=render_mode,
            visual_direction=visual_direction,
        )
        self.session.add(snapshot)
        await self._queue_render(run, {"operation": "initial"})
        await self.session.commit()
        return run

    async def get_presentation(self, presentation_id: uuid.UUID) -> dict:
        run = await self._get(PresentationRun, presentation_id, "演示稿不存在")
        if run.research_task_id is not None:
            task = await self._get(ResearchTask, run.research_task_id, "Deep Research 任务不存在")
            if task.status in {ResearchTaskStatus.FAILED, ResearchTaskStatus.CANCELLED}:
                run.status = PresentationStatus.BLOCKED
            elif (
                run.status == PresentationStatus.READY
                and self._research_fingerprint(task) != run.upstream_fingerprint
            ):
                run.status = PresentationStatus.STALE
            artifact = (
                None
                if run.status in {PresentationStatus.BLOCKED, PresentationStatus.STALE}
                else await self._latest_artifact(run.id)
            )
            await self.session.commit()
            return self._serialize_presentation(run, artifact)
        decision = await self._latest_trust_decision(run.solution_run_id)
        if decision is None or decision.action == TrustAction.BLOCK:
            run.status = PresentationStatus.BLOCKED
        elif (
            decision.version != run.upstream_trust_version
            and run.status == PresentationStatus.READY
        ):
            run.status = PresentationStatus.STALE
        claims = await self._released_claims(run.solution_run_id, run.solution_version)
        try:
            await self._assert_current_evidence(claims)
        except AppError as exc:
            run.status = (
                PresentationStatus.BLOCKED
                if exc.code == ErrorCode.EVIDENCE_PERMISSION_REVOKED
                else PresentationStatus.STALE
            )
        artifact = (
            None
            if run.status in {PresentationStatus.BLOCKED, PresentationStatus.STALE}
            else await self._latest_artifact(run.id)
        )
        await self.session.commit()
        return self._serialize_presentation(run, artifact)

    async def get_latest_research_presentation(self, task_id: uuid.UUID) -> dict | None:
        """Return the newest interactive presentation for a Deep Research task."""

        await self._get(ResearchTask, task_id, "Deep Research 任务不存在")
        run = await self.session.scalar(
            select(PresentationRun)
            .where(
                PresentationRun.workspace_id == self.workspace_id,
                PresentationRun.research_task_id == task_id,
                PresentationRun.is_deleted.is_(False),
            )
            .order_by(PresentationRun.created_at.desc())
            .limit(1)
        )
        if run is None:
            return None
        return await self.get_presentation(run.id)

    @staticmethod
    def _research_fingerprint(task: ResearchTask) -> str:
        payload = {
            "report": task.report,
            "findings": task.findings,
            "audit": task.audit,
            "evidence_snapshot": task.evidence_snapshot,
        }
        return hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()

    @classmethod
    def research_html_readiness(cls, task: ResearchTask) -> dict:
        if task.status == ResearchTaskStatus.FAILED:
            return {"can_generate": False, "reason": "研究失败，请先返回研究重试。", "kind": None}
        if task.status == ResearchTaskStatus.CANCELLED:
            return {"can_generate": False, "reason": "此研究已取消。", "kind": None}
        if not cls._research_claims(task):
            return {
                "can_generate": False, "reason": "有可展示的研究发现后即可生成 HTML。",
                "kind": None,
            }
        if task.status == ResearchTaskStatus.COMPLETED and task.report:
            return {"can_generate": True, "reason": None, "kind": "formal"}
        return {
            "can_generate": True, "reason": "研究尚未完成，将按当前发现生成阶段性草稿。",
            "kind": "draft",
        }

    @staticmethod
    def _research_claims(task: ResearchTask) -> list[dict]:
        claims: list[dict] = []
        for index, finding in enumerate(task.findings or [], start=1):
            text_value = str(finding.get("text") or "").strip()
            if not text_value:
                continue
            claims.append(
                {
                    "claim_id": str(finding.get("finding_id") or f"research-finding-{index}"),
                    "text": text_value,
                    "boundary": str(finding.get("boundary") or "pending_confirmation"),
                    "risk_level": "high"
                    if str(finding.get("boundary")) == "pending_confirmation"
                    else "medium",
                }
            )
        return claims

    @staticmethod
    def _research_evidence(task: ResearchTask) -> list[dict]:
        snapshot = task.evidence_snapshot or {}
        result: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for collection in ("experiences", "capabilities"):
            for item in snapshot.get(collection, []) or []:
                data = item.get("data") or {}
                source = item.get("source_snapshot") or {}
                source_id = str(item.get("source_id") or data.get("source_id") or "")
                quote = str(data.get("source_quote") or "").strip()
                if not source_id or not quote:
                    continue
                key = (source_id, quote)
                if key in seen:
                    continue
                seen.add(key)
                result.append(
                    {
                        "evidence_id": f"research:{source_id}:{len(result) + 1}",
                        "source_id": source_id,
                        "source_version": source.get("source_version") or "1",
                        "quote": quote,
                        "location": data.get("source_anchor") or source.get("title") or collection,
                        "source_title": source.get("title"),
                        "source_url": source.get("url"),
                        "source_author": source.get("author"),
                    }
                )
        return result

    async def get_interactive_html(self, presentation_id: uuid.UUID) -> str:
        serialized = await self.get_presentation(presentation_id)
        if serialized["status"] != PresentationStatus.READY.value:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "互动 HTML 尚未通过事实与安全审计",
                status_code=409,
                details={"status": serialized["status"]},
            )
        artifact = await self._latest_artifact(presentation_id)
        if artifact is None or artifact.render_report.get("render_mode") != "interactive":
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "互动 HTML 产物不存在",
                status_code=404,
            )
        if not artifact.render_report.get("fact_binding_passed") or not artifact.render_report.get(
            "security_passed"
        ):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "互动 HTML 未通过事实或安全审计",
                status_code=409,
            )
        document = artifact.html
        if artifact.css:
            style = f"<style>{artifact.css}</style>"
            document = (
                document.replace("</head>", f"{style}</head>", 1)
                if "</head>" in document
                else f"{style}{document}"
            )
        return document

    async def update_block(
        self,
        presentation_id: uuid.UUID,
        block_id: str,
        payload: UpdatePresentationBlockRequest,
    ) -> PresentationRun:
        run = await self._get(PresentationRun, presentation_id, "演示稿不存在")
        self._require_version(run.version, payload.expected_version)
        if run.status in {PresentationStatus.BLOCKED, PresentationStatus.STALE}:
            raise AppError(
                ErrorCode.PRESENTATION_UPSTREAM_NOT_RELEASED, "演示稿上游已失效", status_code=409
            )
        artifact = await self._latest_artifact(run.id)
        if artifact is None or run.spec is None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "演示稿尚未生成", status_code=409)
        if artifact.render_report.get("render_mode") == "interactive":
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "互动演示的事实区块已锁定；请返回上游方案修改并重新生成",
                status_code=409,
            )
        spec = copy.deepcopy(run.spec)
        block = next(
            (
                item
                for page in spec.get("pages", [])
                for item in page.get("blocks", [])
                if item.get("block_id") == block_id
            ),
            None,
        )
        if block is None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "演示区块不存在", status_code=404)
        if payload.text is not None:
            block["text"] = payload.text
            released_claim = await self.session.scalar(
                select(ClaimRecord).where(
                    ClaimRecord.workspace_id == self.workspace_id,
                    ClaimRecord.solution_run_id == run.solution_run_id,
                    ClaimRecord.claim_key == (payload.claim_id or block.get("claim_id")),
                    ClaimRecord.released.is_(True),
                    ClaimRecord.is_deleted.is_(False),
                )
            )
            if block.get("fact_block") and (
                released_claim is None or released_claim.claim_text != payload.text
            ):
                block["needs_claim_review"] = True
                run.status = PresentationStatus.NEEDS_REVIEW
        if payload.color is not None:
            block["color"] = payload.color
        if payload.image_key is not None:
            block["image_key"] = payload.image_key
        if payload.position is not None:
            block["position"] = payload.position
        if payload.locked is not None:
            block["locked"] = payload.locked
            locked = set(run.locked_block_ids)
            (locked.add if payload.locked else locked.discard)(block_id)
            run.locked_block_ids = sorted(locked)
        run.spec = spec
        run.version += 1
        await self._queue_render(run, {"spec_override": spec, "operation": "block_edit"})
        await self.session.commit()
        return run

    async def regenerate(
        self, presentation_id: uuid.UUID, payload: RegeneratePresentationRequest
    ) -> PresentationRun:
        run = await self._get(PresentationRun, presentation_id, "演示稿不存在")
        self._require_version(run.version, payload.expected_version)
        artifact = await self._latest_artifact(run.id)
        if artifact and artifact.render_report.get("render_mode") == "interactive":
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "互动演示不支持局部重生；请从可信输入快照重新创建",
                status_code=409,
            )
        if any(block_id in run.locked_block_ids for block_id in payload.block_ids):
            raise AppError(ErrorCode.VALIDATION_FAILED, "不能重生成已锁定区块", status_code=409)
        run.version += 1
        await self._queue_render(
            run,
            {"block_ids": payload.block_ids, "locked_block_ids": run.locked_block_ids},
        )
        await self.session.commit()
        return run

    async def export(
        self, presentation_id: uuid.UUID, payload: ExportPresentationRequest
    ) -> ExportArtifact:
        run = await self._get(PresentationRun, presentation_id, "演示稿不存在")
        self._require_version(run.version, payload.expected_version)
        if run.status != PresentationStatus.READY:
            raise AppError(
                ErrorCode.PRESENTATION_RENDER_FAILED,
                "演示稿尚未通过渲染验收，不能导出正式版本",
                status_code=409,
            )
        decision = await self._latest_trust_decision(run.solution_run_id)
        if decision is None or decision.action not in {TrustAction.RELEASE, TrustAction.DOWNGRADE}:
            run.status = PresentationStatus.BLOCKED
            raise AppError(
                ErrorCode.PRESENTATION_UPSTREAM_NOT_RELEASED,
                "上游可信状态已变化，导出被阻断",
                status_code=409,
            )
        claims = await self._released_claims(run.solution_run_id, run.solution_version)
        try:
            await self._assert_current_evidence(claims)
        except AppError as exc:
            run.status = (
                PresentationStatus.BLOCKED
                if exc.code == ErrorCode.EVIDENCE_PERMISSION_REVOKED
                else PresentationStatus.STALE
            )
            await self.session.commit()
            raise
        artifact = await self._latest_artifact(run.id)
        if artifact is None:
            raise AppError(ErrorCode.PRESENTATION_RENDER_FAILED, "HTML 产物不存在", status_code=409)
        if (
            artifact.render_report.get("render_mode") == "interactive"
            and payload.export_type != "html"
        ):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "互动演示当前只支持 HTML 导出",
                status_code=409,
            )
        existing = await self.session.scalar(
            select(ExportArtifact).where(
                ExportArtifact.workspace_id == self.workspace_id,
                ExportArtifact.presentation_id == run.id,
                ExportArtifact.html_artifact_id == artifact.id,
                ExportArtifact.export_type == payload.export_type,
                ExportArtifact.is_deleted.is_(False),
            )
        )
        if existing is not None:
            if existing.status == ExportStatus.FAILED:
                existing.status = ExportStatus.QUEUED
                existing.error_code = None
                task = await self.session.scalar(
                    select(WorkflowTask).where(
                        WorkflowTask.workspace_id == self.workspace_id,
                        WorkflowTask.kind == "presentation_export",
                        WorkflowTask.target_id == existing.id,
                        WorkflowTask.is_deleted.is_(False),
                    )
                )
                if task is None:
                    task = self._task("presentation_export", existing.id, trace_id=run.trace_id)
                    self.session.add(task)
                task.status = WorkflowTaskStatus.QUEUED
                task.stage = "queued"
                task.available_at = datetime.now(UTC)
                task.attempt_count = 0
                task.error_code = None
                task.error_summary = None
                task.finished_at = None
                await self.session.commit()
            return existing
        export = ExportArtifact(
            workspace_id=self.workspace_id,
            presentation_id=run.id,
            html_artifact_id=artifact.id,
            export_type=payload.export_type,
            status=ExportStatus.QUEUED,
            provider_mode="pending",
        )
        self.session.add(export)
        await self.session.flush()
        self.session.add(self._task("presentation_export", export.id, trace_id=run.trace_id))
        await self.session.commit()
        return export

    async def _build_input_snapshot(
        self,
        run: PresentationRun,
        claims: list[ClaimRecord],
        profile: StyleProfile,
        template: StyleTemplateVersion | None,
        *,
        render_mode: str = "deterministic",
        visual_direction: str | None = None,
    ) -> PresentationInputSnapshot:
        claim_ids = [item.id for item in claims]
        links = list(
            (
                await self.session.scalars(
                    select(ClaimEvidenceLink).where(
                        ClaimEvidenceLink.workspace_id == self.workspace_id,
                        ClaimEvidenceLink.claim_id.in_(claim_ids),
                        ClaimEvidenceLink.is_deleted.is_(False),
                    )
                )
            ).all()
        )
        evidence_ids = {item.evidence_id for item in links}
        evidence = list(
            (
                await self.session.scalars(
                    select(EvidenceRecord)
                    .join(Source, Source.id == EvidenceRecord.source_id)
                    .where(
                        EvidenceRecord.workspace_id == self.workspace_id,
                        EvidenceRecord.id.in_(evidence_ids),
                        *current_evidence_source_conditions(),
                        EvidenceRecord.is_deleted.is_(False),
                    )
                )
            ).all()
        )
        return PresentationInputSnapshot(
            workspace_id=self.workspace_id,
            presentation_id=run.id,
            version=run.version,
            schema_version="presentation-input-v1",
            snapshot_data={
                "schema_version": "presentation-input-v1",
                "title": "淘到宝可信方案",
                "solution_run_id": str(run.solution_run_id),
                "solution_version": run.solution_version,
                "trust_version": run.upstream_trust_version,
                "style_profile_id": str(profile.id),
                "style_version": profile.version,
                "style_template": (
                    {
                        "candidate_id": str(template.candidate_id),
                        "version": template.version,
                        "compiled_template_hash": template.compiled_template_hash,
                        "compiled_template": template.compiled_template_json,
                    }
                    if template is not None
                    else None
                ),
                "audience": run.audience,
                "language": run.language,
                "render_mode": render_mode,
                "visual_direction": visual_direction,
                "released_claims": [
                    {
                        "claim_id": item.claim_key,
                        "text": item.claim_text,
                        "boundary": item.boundary,
                        "risk_level": item.risk_level,
                    }
                    for item in claims
                ],
                "evidence": [
                    {
                        "evidence_id": str(item.id),
                        "source_id": str(item.source_id),
                        "source_version": item.source_version,
                        "quote": item.quote,
                        "location": item.location,
                    }
                    for item in evidence
                ],
            },
        )

    async def _confirmed_template(
        self, profile: StyleProfile
    ) -> StyleTemplateVersion | None:
        reference = profile.visual_json.get("confirmed_template")
        requires_template = "template_generation" in profile.visual_json
        if not reference:
            if requires_template:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "必须先人工确认一个候选模板",
                    status_code=409,
                )
            return None
        try:
            candidate_id = uuid.UUID(str(reference["candidate_id"]))
            version = int(reference["version"])
            expected_hash = str(reference["compiled_template_hash"])
        except (KeyError, TypeError, ValueError) as exc:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "已确认模板引用格式无效",
                status_code=409,
            ) from exc
        template = await self.session.scalar(
            select(StyleTemplateVersion).where(
                StyleTemplateVersion.workspace_id == self.workspace_id,
                StyleTemplateVersion.style_profile_id == profile.id,
                StyleTemplateVersion.candidate_id == candidate_id,
                StyleTemplateVersion.version == version,
                StyleTemplateVersion.status == StyleTemplateStatus.CONFIRMED,
                StyleTemplateVersion.compiled_template_hash == expected_hash,
                StyleTemplateVersion.is_deleted.is_(False),
            )
        )
        if template is None:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "已确认模板快照不存在或哈希不一致",
                status_code=409,
            )
        return template

    async def _released_claims(
        self, run_id: uuid.UUID, candidate_version: int
    ) -> list[ClaimRecord]:
        return list(
            (
                await self.session.scalars(
                    select(ClaimRecord).where(
                        ClaimRecord.workspace_id == self.workspace_id,
                        ClaimRecord.solution_run_id == run_id,
                        ClaimRecord.candidate_version == candidate_version,
                        ClaimRecord.released.is_(True),
                        ClaimRecord.is_deleted.is_(False),
                    )
                )
            ).all()
        )

    async def _assert_current_evidence(self, claims: list[ClaimRecord]) -> None:
        required_claim_ids = {
            item.id
            for item in claims
            if item.boundary in {"historical_fact", "enterprise_capability"}
        }
        if not required_claim_ids:
            return
        links = list(
            (
                await self.session.scalars(
                    select(ClaimEvidenceLink).where(
                        ClaimEvidenceLink.workspace_id == self.workspace_id,
                        ClaimEvidenceLink.claim_id.in_(required_claim_ids),
                        ClaimEvidenceLink.is_deleted.is_(False),
                    )
                )
            ).all()
        )
        linked_claim_ids = {item.claim_id for item in links}
        if not required_claim_ids.issubset(linked_claim_ids):
            raise AppError(
                ErrorCode.PRESENTATION_UPSTREAM_NOT_RELEASED,
                "正式主张缺少可发布证据，不能生成或导出演示稿",
                status_code=409,
            )
        evidence_ids = {item.evidence_id for item in links}
        evidence = list(
            (
                await self.session.scalars(
                    select(EvidenceRecord).where(
                        EvidenceRecord.workspace_id == self.workspace_id,
                        EvidenceRecord.id.in_(evidence_ids),
                        EvidenceRecord.is_deleted.is_(False),
                    )
                )
            ).all()
        )
        if {item.id for item in evidence} != evidence_ids:
            raise AppError(
                ErrorCode.EVIDENCE_PERMISSION_REVOKED,
                "演示稿证据记录已失效",
                status_code=409,
            )
        sources = {
            item.id: item
            for item in (
                await self.session.scalars(
                    select(Source).where(
                        Source.workspace_id == self.workspace_id,
                        Source.id.in_({item.source_id for item in evidence}),
                        Source.is_deleted.is_(False),
                    )
                )
            ).all()
        }
        for item in evidence:
            source = sources.get(item.source_id)
            if (
                source is None
                or item.permission_status != "granted"
                or source.status != SourceStatus.COMPLETED
                or source.freshness_status
                in {SourceFreshness.PERMISSION_DENIED, SourceFreshness.DELETED}
            ):
                raise AppError(
                    ErrorCode.EVIDENCE_PERMISSION_REVOKED,
                    "演示稿证据来源不可复用",
                    status_code=409,
                )
            if not evidence_source_is_current(item, source):
                raise AppError(
                    ErrorCode.EVIDENCE_VERSION_STALE,
                    "演示稿证据来源版本已变化",
                    status_code=409,
                )

    async def _queue_render(self, run: PresentationRun, payload: dict) -> None:
        task = await self.session.scalar(
            select(WorkflowTask).where(
                WorkflowTask.workspace_id == self.workspace_id,
                WorkflowTask.kind == "presentation_render",
                WorkflowTask.target_id == run.id,
                WorkflowTask.is_deleted.is_(False),
            )
        )
        if task is None:
            task = self._task("presentation_render", run.id, trace_id=run.trace_id)
            self.session.add(task)
        task.status = WorkflowTaskStatus.QUEUED
        task.stage = "queued"
        task.payload = payload
        task.available_at = datetime.now(UTC)
        task.attempt_count = 0
        task.finished_at = None
        task.error_code = None
        run.status = PresentationStatus.QUEUED

    async def _latest_artifact(self, presentation_id: uuid.UUID) -> HtmlArtifact | None:
        return await self.session.scalar(
            select(HtmlArtifact)
            .where(
                HtmlArtifact.workspace_id == self.workspace_id,
                HtmlArtifact.presentation_id == presentation_id,
                HtmlArtifact.is_deleted.is_(False),
            )
            .order_by(HtmlArtifact.version.desc())
            .limit(1)
        )

    async def _latest_trust_decision(self, run_id: uuid.UUID) -> TrustDecisionRecord | None:
        return await self.session.scalar(
            select(TrustDecisionRecord)
            .where(
                TrustDecisionRecord.workspace_id == self.workspace_id,
                TrustDecisionRecord.solution_run_id == run_id,
                TrustDecisionRecord.is_deleted.is_(False),
            )
            .order_by(TrustDecisionRecord.version.desc())
            .limit(1)
        )

    async def _get(self, model, entity_id: uuid.UUID, message: str):
        filters = [
            model.id == entity_id,
            model.workspace_id == self.workspace_id,
            model.is_deleted.is_(False),
        ]
        if model is ResearchTask:
            filters.append(model.created_by_id == self.user_id)
        elif model is PresentationRun:
            own_research = select(ResearchTask.id).where(
                ResearchTask.id == model.research_task_id,
                ResearchTask.workspace_id == self.workspace_id,
                ResearchTask.created_by_id == self.user_id,
                ResearchTask.is_deleted.is_(False),
            ).exists()
            filters.append(model.research_task_id.is_(None) | own_research)
        item = await self.session.scalar(select(model).where(*filters))
        if item is None:
            raise AppError(ErrorCode.VALIDATION_FAILED, message, status_code=404)
        return item

    def _task(self, kind: str, target_id: uuid.UUID, *, trace_id: str | None = None):
        return WorkflowTask(
            workspace_id=self.workspace_id,
            kind=kind,
            target_id=target_id,
            status=WorkflowTaskStatus.QUEUED,
            stage="queued",
            trace_id=trace_id or str(uuid.uuid4()),
            payload={},
            attempt_count=0,
            max_attempts=3,
            available_at=datetime.now(UTC),
            deadline_at=datetime.now(UTC) + timedelta(seconds=120),
        )

    @staticmethod
    def _require_version(current: int, expected: int) -> None:
        if current != expected:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "资源版本已变化，请刷新后重试",
                status_code=409,
                details={"current_version": current},
            )

    @staticmethod
    def _serialize_presentation(run: PresentationRun, artifact: HtmlArtifact | None) -> dict:
        return {
            "id": str(run.id),
            "solution_run_id": str(run.solution_run_id) if run.solution_run_id else None,
            "research_task_id": str(run.research_task_id) if run.research_task_id else None,
            "solution_version": run.solution_version,
            "style_profile_id": str(run.style_profile_id),
            "style_version": run.style_version,
            "status": run.status.value,
            "trace_id": run.trace_id,
            "mode": run.mode,
            "audience": run.audience,
            "language": run.language,
            "requested_outputs": run.requested_outputs,
            "render_mode": (artifact.render_report.get("render_mode") if artifact else None)
            or "deterministic",
            "spec": run.spec,
            "locked_block_ids": run.locked_block_ids,
            "version": run.version,
            "upstream_trust_version": run.upstream_trust_version,
            "error_code": run.error_code,
            "artifact": (
                {
                    "artifact_id": str(artifact.id),
                    "version": artifact.version,
                    "html": artifact.html,
                    "css": artifact.css,
                    "assets": artifact.assets,
                    "render_report": artifact.render_report,
                    "provider_mode": artifact.provider_mode,
                }
                if artifact
                else None
            ),
        }
