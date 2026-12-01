import json
import re
import uuid
from datetime import UTC, datetime

from sqlalchemy import String, case, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.ai.embedding import AssetType, EmbeddingProvider, cosine_similarity
from app.contracts.ai import AIEngine
from app.db.models import (
    Capability,
    Experience,
    ReviewStatus,
    Source,
    SourceFreshness,
    SourceStatus,
)
from app.integrations.lightweight_document_parser import is_procurement_procedure

_TERM_PATTERN = re.compile(
    r"[0-9]+(?:\.[0-9]+)?(?:\s*(?:%|万|ms|QPS|TPS|秒))?|[A-Za-z][A-Za-z0-9_-]*|[\u3400-\u9fff]+",
    re.I,
)
_STOP_BIGRAMS = {
    "至少", "不低", "低于", "系统", "要求", "支持", "提供", "应当", "必须",
    "文件", "规定", "进行", "相关", "按照", "情况", "内容", "采用",
}


def search_terms(query: str) -> list[str]:
    terms = []
    for match in _TERM_PATTERN.finditer(query.casefold()):
        token = match.group()
        if "\u3400" <= token[0] <= "\u9fff":
            terms.extend(
                token[index:index + 2]
                for index in range(len(token) - 1)
                if token[index:index + 2] not in _STOP_BIGRAMS
            )
        else:
            terms.append(token)
    return list(dict.fromkeys(terms))[:24]


def is_administrative_clause(query: str) -> bool:
    lines = [line.strip() for line in query.splitlines() if line.strip()]
    beginning = " ".join(lines[:4])
    authorization = "法定代表人授权委托书" in beginning and (
        "代理人" in query and ("签字" in query or "签章" in query)
    )
    cover = len(lines) <= 9 and any(
        line in {"采购文件", "招标文件", "竞争性磋商文件"} for line in lines[:4]
    ) and bool(re.search(r"(?:19|20)\d{2}\s*年", query))
    return authorization or cover or is_procurement_procedure(query)


class RetrievalService:
    def __init__(self, session: AsyncSession, workspace_id: uuid.UUID) -> None:
        self.session = session
        self.workspace_id = workspace_id

    async def retrieve(
        self,
        query: str,
        *,
        context: dict | None = None,
        ai_engine: AIEngine | None = None,
        embedding_provider: EmbeddingProvider | None = None,
    ) -> dict:
        intent: dict = {}
        query_vector: list[float] | None = None
        if ai_engine is not None and context is not None:
            intent = await ai_engine.extract_search_intent(context)
        if embedding_provider is not None:
            embedding_text = str(intent.get("embedding_text") or query)
            query_vector = (await embedding_provider.embed(embedding_text, AssetType.QUERY)).vector
        experience_query = str(intent.get("experience_query_text") or query)
        capability_query = str(intent.get("capability_query_text") or query)
        experience_statement = self._statement(Experience, experience_query, query_vector, limit=3)
        capability_statement = self._statement(Capability, capability_query, query_vector, limit=5)
        experiences = list((await self.session.scalars(experience_statement)).all())
        capabilities = list((await self.session.scalars(capability_statement)).all())
        missing = list(intent.get("missing_information") or [])
        return {
            "experiences": [
                self._snapshot(item, experience_query, query_vector) for item in experiences
            ],
            "capabilities": [
                self._snapshot(item, capability_query, query_vector) for item in capabilities
            ],
            "conflicts": [],
            "missing_information": missing,
            "gap_summary": "；".join(missing) or None,
            "can_generate_solution": bool(experiences or capabilities),
            "created_at": datetime.now(UTC).isoformat(),
        }

    async def matrix_candidates(self, query: str, embedding_provider=None) -> list[dict]:
        if is_administrative_clause(query):
            return []
        vector = None
        if embedding_provider is not None:
            from app.ai.model_client import ModelClientError

            try:
                vector = (await embedding_provider.embed(query, AssetType.QUERY)).vector
            except (ModelClientError, TimeoutError):
                vector = None
        metric_terms = re.findall(r"(?<![a-z])(?:rpo|rto)(?![a-z])", query.casefold())
        terms = list(dict.fromkeys([*metric_terms, *search_terms(query)]))[:24]
        candidates = []
        for model, kind in ((Experience, "experience"), (Capability, "capability")):
            pool = {}
            if terms:
                statement = self._statement(
                    model, query, None, limit=24, matrix_terms=terms
                )
                pool.update((asset.id, asset) for asset in await self.session.scalars(statement))
            if vector is not None:
                statement = self._statement(model, "", vector, limit=24)
                pool.update((asset.id, asset) for asset in await self.session.scalars(statement))
            for asset in pool.values():
                scope = asset.data.get("source_chunk") or asset.data.get("source_quote") or ""
                searchable = " ".join(
                    [
                        str(asset.data.get(key, ""))
                        for key in ("name", "description", "applicable_problem")
                    ]
                    + [str(scope)]
                ).casefold()
                lexical_hits = sum(term in searchable for term in terms if not term[0].isdigit())
                similarity = (
                    cosine_similarity(list(asset.embedding), vector)
                    if vector is not None and asset.embedding is not None else 0.0
                )
                availability_context = "可用率" in query and "可用性" in searchable
                if (
                    not availability_context
                    and lexical_hits < 2
                    and (not lexical_hits or similarity < 0.78)
                ):
                    continue
                snapshot = self._snapshot(asset, query, vector)
                snapshot["match_reasons"].append(f"matrix_lexical_hits={lexical_hits}")
                snapshot["match_reasons"].append(
                    f"matrix_embedding={'on' if vector is not None else 'off'}"
                )
                candidates.append((lexical_hits, similarity, {"type": kind, **snapshot}))
        candidates.sort(key=lambda item: (-item[0], -item[1], item[2]["id"]))
        return [snapshot for _, _, snapshot in candidates]

    def _statement(
        self, model, query: str, query_vector: list[float] | None, *, limit: int, matrix_terms=None
    ):
        filters = [
            model.workspace_id == self.workspace_id,
            model.review_status == ReviewStatus.VERIFIED,
            model.embedding_ready.is_(True),
            model.embedding.is_not(None),
            model.source_version_at_review == Source.content_version,
            model.is_deleted.is_(False),
            Source.workspace_id == self.workspace_id,
            Source.status == SourceStatus.COMPLETED,
            Source.freshness_status == SourceFreshness.CURRENT,
            Source.is_deleted.is_(False),
        ]
        terms = [term for term in query.strip().split() if term][:5]
        order_by = [model.updated_at.desc()]
        if matrix_terms:
            matches = [
                or_(
                    cast(model.data, String).icontains(term, autoescape=True),
                    Source.content.icontains(term, autoescape=True),
                )
                for term in matrix_terms
            ]
            order_by.insert(0, sum(case((match, 1), else_=0) for match in matches).desc())
        elif terms:
            lexical_match = or_(*(cast(model.data, String).ilike(f"%{term}%") for term in terms))
            order_by.insert(0, lexical_match.desc())
        if query_vector is not None:
            order_by.insert(1 if terms else 0, model.embedding.cosine_distance(query_vector))
        return (
            select(model)
            .options(selectinload(model.source))
            .join(Source, Source.id == model.source_id)
            .where(*filters)
            .order_by(*order_by, model.id)
            .limit(limit)
        )

    @staticmethod
    def _snapshot(asset, query: str, query_vector: list[float] | None) -> dict:
        data_text = str(asset.data).casefold()
        terms = [term.casefold() for term in query.split() if term]
        lexical_hits = sum(term in data_text for term in terms)
        reasons = [f"lexical_hits={lexical_hits}/{len(terms)}"]
        asset_vector = getattr(asset, "embedding", None)
        if query_vector is not None and asset_vector is not None:
            similarity = cosine_similarity(list(asset_vector), query_vector)
            reasons.append(f"semantic_similarity={similarity:.4f}")
        reasons.append(f"source_freshness={SourceFreshness.CURRENT.value}")
        source = asset.source
        evidence_text = json.dumps(asset.data, ensure_ascii=False, sort_keys=True)
        return {
            "id": str(asset.id),
            "source_id": str(asset.source_id),
            "data": asset.data,
            "review_status": asset.review_status.value,
            "embedding_version": getattr(asset, "embedding_version", None),
            "match_reasons": reasons,
            "updated_at": asset.updated_at.isoformat(),
            "source_version": source.content_version,
            "reviewed_source_version": asset.source_version_at_review,
            "source_freshness": source.freshness_status.value,
            "source_title": source.title,
            "source_url": source.source_url,
            "source_snapshot": {
                "source_version": str(source.content_version),
                "reviewed_version": str(asset.source_version_at_review),
                "import_scope": "workspace_shared",
                "imported_by_id": str(getattr(source, "imported_by_id", None) or "") or None,
                "source_created_at": (
                    source.created_at.isoformat() if getattr(source, "created_at", None) else None
                ),
                "available": True,
                "invalid_reason": None,
                "title": source.title,
                "url": source.source_url,
                "author": source.author,
                "source_updated_at": (
                    source.source_updated_at.isoformat()
                    if source.source_updated_at is not None
                    else None
                ),
                "last_synced_at": (
                    source.synced_at.isoformat() if source.synced_at is not None else None
                ),
            },
            "evidence_quote": evidence_text[:8000],
            "evidence_location": {
                "kind": "reviewed_asset_json",
                "path": "data",
                "asset_updated_at": asset.updated_at.isoformat(),
                "source_fingerprint": source.content_fingerprint,
            },
        }
