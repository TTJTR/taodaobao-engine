import uuid

import pytest
from sqlalchemy import inspect
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.dialects.postgresql import dialect as postgresql_dialect
from sqlalchemy.orm import configure_mappers
from sqlalchemy.schema import CreateTable

from app.db.database import create_db_engine
from app.db.models import (
    AIRunRecord,
    Base,
    Capability,
    ClaimEvidenceLink,
    ClaimRecord,
    CustomerProfile,
    EvidenceRecord,
    Experience,
    ExpertCollaboration,
    ExpertContribution,
    ExpertReply,
    ExportArtifact,
    HtmlArtifact,
    HumanReviewRecord,
    IdempotencyRecord,
    IntelligenceItemArtifactLink,
    Job,
    Message,
    NarrativeProfile,
    Presentation,
    PresentationInputSnapshot,
    PresentationRenderSnapshot,
    PresentationRun,
    QualityAttemptRecord,
    RawArtifact,
    ReferenceDeck,
    ResearchStep,
    ResearchTask,
    ResponseMatrixItemVersion,
    RetrievalSnapshotRecord,
    ReviewRecord,
    Session,
    SolutionRun,
    Source,
    StyleProfile,
    StyleTemplateVersion,
    TenderParseVersion,
    TenderRequirement,
    TenderRequirementVersion,
    TrustDecisionRecord,
    User,
    VisualStyleProfile,
    WorkflowTask,
)

MODELS = [
    User,
    Source,
    CustomerProfile,
    Experience,
    Capability,
    Session,
    Message,
    SolutionRun,
    Job,
    ReviewRecord,
    AIRunRecord,
    ResearchTask,
    ResearchStep,
    ExpertContribution,
    ExpertCollaboration,
    ExpertReply,
    RetrievalSnapshotRecord,
    ClaimRecord,
    EvidenceRecord,
    ClaimEvidenceLink,
    QualityAttemptRecord,
    TrustDecisionRecord,
    HumanReviewRecord,
    WorkflowTask,
    ReferenceDeck,
    NarrativeProfile,
    StyleProfile,
    StyleTemplateVersion,
    PresentationRun,
    PresentationInputSnapshot,
    PresentationRenderSnapshot,
    HtmlArtifact,
    ExportArtifact,
    RawArtifact,
    IntelligenceItemArtifactLink,
    TenderParseVersion,
    TenderRequirement,
    TenderRequirementVersion,
    ResponseMatrixItemVersion,
]


def test_all_core_models_use_uuid_and_soft_delete_audit_columns() -> None:
    for model in MODELS:
        table = model.__table__
        assert isinstance(table.c.id.type, UUID)
        assert {"created_at", "updated_at", "is_deleted"}.issubset(table.c.keys())
        instance = model()
        instance.id = uuid.uuid4()
        assert isinstance(instance.id, uuid.UUID)


def test_dynamic_fields_use_postgresql_jsonb() -> None:
    assert isinstance(CustomerProfile.__table__.c.profile.type, JSONB)
    assert isinstance(Experience.__table__.c.data.type, JSONB)
    assert isinstance(Capability.__table__.c.data.type, JSONB)
    assert isinstance(SolutionRun.__table__.c.profile_snapshot.type, JSONB)
    assert isinstance(SolutionRun.__table__.c.retrieval_snapshot.type, JSONB)
    assert isinstance(SolutionRun.__table__.c.result.type, JSONB)
    assert isinstance(IdempotencyRecord.__table__.c.response_data.type, JSONB)
    assert isinstance(NarrativeProfile.__table__.c.rules.type, JSONB)
    assert isinstance(VisualStyleProfile.__table__.c.palette.type, JSONB)
    assert isinstance(VisualStyleProfile.__table__.c.typography.type, JSONB)
    assert isinstance(VisualStyleProfile.__table__.c.layout_grammar.type, JSONB)
    assert isinstance(StyleTemplateVersion.__table__.c.compiled_template_json.type, JSONB)
    assert isinstance(Presentation.__table__.c.spec.type, JSONB)
    assert isinstance(PresentationRenderSnapshot.__table__.c.fact_ledger_json.type, JSONB)
    assert isinstance(PresentationRenderSnapshot.__table__.c.render_ir_json.type, JSONB)
    assert isinstance(HtmlArtifact.__table__.c.artifact_paths.type, JSONB)


def test_idempotency_record_has_workspace_key_uniqueness() -> None:
    constraints = {constraint.name for constraint in IdempotencyRecord.__table__.constraints}
    assert "uq_idempotency_records_workspace_key" in constraints
    assert IdempotencyRecord.__table__.c.request_hash.type.length == 64


def test_expected_relationships_configure_without_ambiguity() -> None:
    configure_mappers()

    assert set(inspect(Source).relationships.keys()) == {
        "customer_profile",
        "imported_by",
        "experience",
        "capabilities",
    }
    assert {"messages", "solution_runs"}.issubset(inspect(Session).relationships.keys())
    assert {"request_message", "response_messages"}.issubset(
        inspect(SolutionRun).relationships.keys()
    )
    assert {"narrative_profile", "presentations", "template_versions"}.issubset(
        inspect(VisualStyleProfile).relationships.keys()
    )
    assert {"solution_run", "style_profile", "html_artifacts", "render_snapshots"}.issubset(
        inspect(Presentation).relationships.keys()
    )


def test_presentation_model_compatibility_aliases() -> None:
    assert StyleProfile is VisualStyleProfile
    assert PresentationRun is Presentation


def test_metadata_contains_core_and_idempotency_tables() -> None:
    assert set(Base.metadata.tables) == {
        "users",
        "workspace_model_connections",
        "sources",
        "source_chunk_checkpoints",
        "customer_profiles",
        "customer_profile_versions",
        "experiences",
        "capabilities",
        "sessions",
        "messages",
        "solution_runs",
        "jobs",
        "idempotency_records",
        "invitation_redemptions",
        "invitation_redemption_uses",
        "review_records",
        "ai_run_records",
        "research_tasks",
        "research_steps",
        "expert_contributions",
        "expert_collaborations",
        "expert_replies",
        "retrieval_snapshot_records",
        "claim_records",
        "evidence_records",
        "claim_evidence_links",
        "quality_attempt_records",
        "trust_decision_records",
        "human_review_records",
        "workflow_tasks",
        "reference_decks",
        "narrative_profiles",
        "style_profiles",
        "style_template_versions",
        "presentation_runs",
        "presentation_input_snapshots",
        "presentation_render_snapshots",
        "html_artifacts",
        "export_artifacts",
        "search_runs",
        "intelligence_search_templates",
        "raw_artifacts",
        "intelligence_items",
        "intelligence_item_artifact_links",
        "intelligence_snapshots",
        "profile_intelligence_proposals",
        "tender_documents",
        "tender_parse_versions",
        "tender_requirements",
        "tender_requirement_versions",
        "response_matrices",
        "response_matrix_items",
        "response_matrix_item_versions",
        "rehearsal_sessions",
        "rehearsal_turns",
        "rehearsal_reports",
    }


def test_all_tables_compile_to_postgresql_ddl() -> None:
    statements = [
        str(CreateTable(table).compile(dialect=postgresql_dialect()))
        for table in Base.metadata.sorted_tables
    ]

    assert len(statements) == len(Base.metadata.tables)
    assert all("UUID" in statement for statement in statements)


def test_database_engine_requires_asyncpg_driver() -> None:
    with pytest.raises(ValueError, match=r"postgresql\+asyncpg"):
        create_db_engine("sqlite+aiosqlite:///local.db")
