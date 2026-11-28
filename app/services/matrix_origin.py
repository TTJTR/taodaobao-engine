"""Verify that a matrix origin still points to an approved requirement and source."""

import hashlib
import uuid

from sqlalchemy import select

from app.db.models import (
    Capability,
    Experience,
    ResponseMatrix,
    ResponseMatrixItem,
    ReviewStatus,
    Source,
    SourceFreshness,
    SourceStatus,
    TenderRequirement,
)


def requires_matrix_origin(boundary: str, text: str) -> bool:
    return boundary in {"enterprise_capability", "historical_fact"} and bool(text.strip())


async def current_matrix_origins(session, workspace_id, matrix_id, *, review_item_id=None):
    rows = (
        await session.execute(
            select(ResponseMatrixItem, TenderRequirement)
            .join(ResponseMatrix, ResponseMatrix.id == ResponseMatrixItem.matrix_id)
            .join(TenderRequirement, TenderRequirement.id == ResponseMatrixItem.requirement_id)
            .where(
                ResponseMatrix.id == uuid.UUID(str(matrix_id)),
                ResponseMatrix.workspace_id == workspace_id,
                ResponseMatrix.is_deleted.is_(False),
                ResponseMatrixItem.workspace_id == workspace_id,
                ResponseMatrixItem.is_deleted.is_(False),
                (
                    ResponseMatrixItem.review_status == "approved"
                    if review_item_id is None
                    else ResponseMatrixItem.id == review_item_id
                ),
                TenderRequirement.workspace_id == workspace_id,
                TenderRequirement.is_deleted.is_(False),
            )
        )
    ).all()
    origins = []
    for item, requirement in rows:
        verification = item.verification or {}
        if (
            verification.get("state") != "supported"
            or verification.get("requirement_version") != requirement.version
        ):
            continue
        item_origins = []
        for entry in verification.get("evidence", []):
            if entry["outcome"] != "met":
                continue
            source = await session.scalar(
                select(Source).where(
                    Source.id == uuid.UUID(entry["source_id"]),
                    Source.workspace_id == workspace_id,
                    Source.is_deleted.is_(False),
                    Source.status == SourceStatus.COMPLETED,
                    Source.freshness_status == SourceFreshness.CURRENT,
                    Source.content_version == entry["source_version"],
                )
            )
            quote = entry["quote"]
            if (
                source is None
                or not quote
                or quote not in (source.content or "")
                or hashlib.sha256(quote.encode("utf8")).hexdigest() != entry["quote_sha256"]
            ):
                continue
            asset_kind = None
            for model in (Experience, Capability):
                asset = await session.scalar(
                    select(model.id).where(
                        model.id == uuid.UUID(entry["asset_id"]),
                        model.workspace_id == workspace_id,
                        model.source_id == source.id,
                        model.is_deleted.is_(False),
                        model.review_status == ReviewStatus.VERIFIED,
                        model.source_version_at_review == source.content_version,
                    )
                )
                if asset is not None:
                    asset_kind = model.__tablename__
                    break
            if asset_kind:
                item_origins.append(
                    {
                        "matrix_id": str(matrix_id),
                        "item_id": str(item.id),
                        "item_version": item.version,
                        "requirement_id": str(requirement.id),
                        "requirement_version": requirement.version,
                        "requirement_text": requirement.requirement_text,
                        "verification_state": "supported",
                        "source_title": source.title,
                        "asset_kind": asset_kind,
                        "slice": entry,
                    }
                )
        checks = verification.get("capability_checks") or []
        active_quotes = {origin["slice"]["quote_sha256"] for origin in item_origins}
        if all(
            check["outcome"] == "met"
            and check["quote_hashes"]
            and set(check["quote_hashes"]) <= active_quotes
            for check in checks
        ):
            origins.extend(item_origins)
    return origins


async def claim_origin_is_current(session, workspace_id, claim) -> bool:
    origin = getattr(claim, "matrix_origin", None)
    if origin is None:
        return False
    if claim.claim_text.strip() != origin["slice"]["quote"]:
        return False
    return origin in await current_matrix_origins(session, workspace_id, origin["matrix_id"])


def include_matrix_evidence(snapshot, origins):
    """Prioritize approved excerpts within the frozen retrieval contract's caps."""
    for lane, limit in (("experiences", 3), ("capabilities", 5)):
        primary = {}
        for origin in origins:
            if origin["asset_kind"] != lane:
                continue
            citation = origin["slice"]
            version = citation["source_version"]
            row = primary.setdefault(
                citation["asset_id"],
                {
                    "id": citation["asset_id"],
                    "source_id": citation["source_id"],
                    "source_version": version,
                    "reviewed_source_version": version,
                    "evidence_quote": "",
                    "evidence_location": {"kind": "source_quote", "path": "content"},
                    "match_reasons": ["approved_matrix_evidence"],
                    "data": {"name": origin["source_title"], "description": "", "solution": ""},
                    "source_snapshot": {
                        "source_version": str(version),
                        "reviewed_version": str(version),
                        "import_scope": "workspace_shared",
                        "title": origin["source_title"],
                    },
                },
            )
            row["evidence_quote"] += citation["quote"] + "\n"
            text_key = "solution" if lane == "experiences" else "description"
            row["data"][text_key] = row["evidence_quote"].strip()
            row["data"].pop("description" if text_key == "solution" else "solution", None)
        snapshot[lane] = [
            *primary.values(),
            *(row for row in snapshot.get(lane, []) if row["id"] not in primary),
        ][:limit]
    if origins:
        snapshot["can_generate_solution"] = True
    return snapshot
