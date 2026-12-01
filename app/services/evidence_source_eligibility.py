"""Current workspace source eligibility for persisted evidence."""

from app.db.models import EvidenceRecord, Source, SourceFreshness, SourceStatus


def current_evidence_source_conditions():
    return (
        Source.id == EvidenceRecord.source_id,
        Source.workspace_id == EvidenceRecord.workspace_id,
        Source.is_deleted.is_(False),
        Source.status == SourceStatus.COMPLETED,
        Source.freshness_status == SourceFreshness.CURRENT,
        Source.content_version == EvidenceRecord.source_version,
        Source.content_version == EvidenceRecord.reviewed_source_version,
        EvidenceRecord.permission_status == "granted",
    )


def evidence_source_is_current(evidence: EvidenceRecord, source: Source | None) -> bool:
    return bool(
        source
        and source.id == evidence.source_id
        and source.workspace_id == evidence.workspace_id
        and not source.is_deleted
        and source.status == SourceStatus.COMPLETED
        and source.freshness_status == SourceFreshness.CURRENT
        and source.content_version == evidence.source_version == evidence.reviewed_source_version
        and evidence.permission_status == "granted"
    )
