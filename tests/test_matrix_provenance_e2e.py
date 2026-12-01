import os
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_evidence_guard import _slide

from app.core.errors import AppError
from app.db.models import (
    Capability,
    CustomerProfile,
    ProfileStatus,
    ReviewStatus,
    Source,
    SourceFreshness,
    SourcePurpose,
    SourceStatus,
    SourceType,
    User,
)
from app.schemas.trust import SolutionV2Payload
from app.services.evidence_guard import EvidenceGuard
from app.services.fact_ledger_service import FactLedgerService
from app.services.matrix_origin import current_matrix_origins
from app.services.retrieval_service import RetrievalService
from app.services.session_service import SessionService
from app.services.tender_service import TenderService
from app.services.trust_gate import TrustPersistenceService, build_safe_solution

DATABASE = os.environ.get("TEST_DATABASE_URL")
LIVE_SMOKE = os.environ.get("MATRIX_BAILIAN_SMOKE") == "1"


@pytest.mark.skipif(not DATABASE, reason="TEST_DATABASE_URL is not configured")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "live",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(not LIVE_SMOKE, reason="opt-in Bailian smoke"),
            id="bailian",
        ),
    ],
)
async def test_matrix_sla_ledger_and_render_guard(monkeypatch, live):
    db = create_async_engine(DATABASE)
    factory = async_sessionmaker(db, expire_on_commit=False, autoflush=False)
    workspace = uuid.uuid4()
    try:
        async with factory() as session:
            user = User(workspace_id=workspace, feishu_user_id=str(uuid.uuid4()), name="Test")
            profile = CustomerProfile(
                workspace_id=workspace,
                customer_name="Test",
                profile={},
                status=ProfileStatus.CONFIRMED,
            )
            session.add_all([user, profile])
            await session.flush()
            now = datetime.now(UTC)

            async def add_asset(content, updated_at):
                original = Source(
                    workspace_id=workspace, imported_by_id=user.id, type=SourceType.PASTED_TEXT,
                    purpose=SourcePurpose.CAPABILITY, title="Synthetic SLA", content=content,
                    status=SourceStatus.COMPLETED, freshness_status=SourceFreshness.CURRENT,
                    content_version=1,
                )
                session.add(original)
                await session.flush()
                asset = Capability(
                    workspace_id=workspace, source_id=original.id,
                    data={"name": "支持监控可用率"}, review_status=ReviewStatus.VERIFIED,
                    source_version_at_review=1, updated_at=updated_at, embedding_ready=True,
                    embedding=[1.0] + [0.0] * 1023,
                )
                session.add(asset)
                await session.flush()
                return original, asset

            for index in range(5):
                await add_asset("支持监控可用率。", now + timedelta(seconds=index))
            await session.commit()
            service = TenderService(session, workspace, user.id)
            tender = await service.create_tender(
                title="Synthetic tender", customer_profile_id=profile.id,
                pasted_text="生产环境系统可用率至少 99.99%",
                content_base64=None, filename=None, mime_type=None,
            )
            _, run = await _start_run(session, workspace, user.id, profile.id)
            embedding = SimpleNamespace(embed=AsyncMock(
                return_value=SimpleNamespace(vector=[1.0] + [0.0] * 1023)
            ))
            matrix_engine = None
            if live:
                from app.ai.engine import BailianAIEngine
                from app.ai.model_client import BailianChatClient, BailianSettings
                matrix_engine = BailianAIEngine(BailianChatClient(BailianSettings.from_env()))
            first = await service.create_matrix(
                tender.id, [], [], None, embedding_provider=embedding, ai_engine=matrix_engine
            )
            _, items = await service.get_matrix(first.id)
            assert items[0].verification["state"] == "insufficient"
            if live:
                assert items[0].verification["model_check"] == "validated"
            with pytest.raises(AppError) as blocked:
                await service.review_item(first.id, items[0].id, "approve", None, 1, None)
            assert blocked.value.status_code == 409
            await session.commit()

            quote = "生产环境系统可用率达到 99.99%"
            original, asset = await add_asset(quote + "。", now - timedelta(seconds=1))
            await session.commit()

            old = await RetrievalService(session, workspace).retrieve(
                "生产环境系统可用率至少 99.99%"
            )
            assert len(old["capabilities"]) == 5
            assert str(asset.id) not in {row["id"] for row in old["capabilities"]}

            second = await service.create_matrix(
                tender.id, [], [], None, embedding_provider=embedding, ai_engine=matrix_engine
            )
            _, items = await service.get_matrix(second.id)
            item = items[0]
            assert item.verification["state"] == "supported"
            if live:
                assert item.verification["model_check"] == "validated"
            assert item.verification["evidence"][0]["asset_id"] == str(asset.id)
            await service.review_item(second.id, item.id, "approve", None, item.version, None)

            for matrix, claim_text, should_release in [
                (first, quote, False),
                (second, quote.replace("99.99%", "99.999%"), False),
                (second, quote, True),
            ]:
                run.result_version += 1
                run.retrieval_snapshot = {
                    "external_context": {
                        "response_matrix": {
                            "id": str(matrix.id),
                            "approved_evidence": await current_matrix_origins(
                                session, workspace, matrix.id
                            ),
                        }
                    }
                }
                snapshot = {
                    **run.retrieval_snapshot,
                    "capabilities": [
                        {
                            "id": str(asset.id),
                            "source_id": str(original.id),
                            "source_version": 1,
                            "reviewed_source_version": 1,
                            "source_snapshot": {"import_scope": "workspace_shared"},
                            "evidence_quote": quote,
                        }
                    ],
                }
                payload = _payload(asset.id, original.id, quote, claim_text)
                gate = await TrustPersistenceService(session, workspace).persist_and_gate(
                    run, payload, snapshot
                )
                await session.commit()
                ledger = await FactLedgerService(session, workspace).build_ledger(run.id)
                assert bool(ledger.facts) is should_release
                claims = await _claims(session, run)
                assert (
                    bool(build_safe_solution(payload, gate, claims)["capability_composition"])
                    is should_release
                )
                if should_release:
                    fact = ledger.facts[0]
                    assert fact.matrix_origin["item_id"] == str(item.id)
                    assert fact.matrix_origin["item_version"] == item.version
                    assert fact.matrix_origin["slice"]["quote"] in original.content
                    guard = EvidenceGuard()
                    assert guard.validate(_slide(ledger, quote), ledger).passed
                    assert not guard.validate(
                        _slide(ledger, quote.replace("99.99%", "99.999%")), ledger
                    ).passed

            # Run the real orchestrator with a repairable response and the formerly sixth result.
            from app.services import solution_pipeline
            _, live_run = await _start_run(session, workspace, user.id, profile.id, second.id)
            engine = SimpleNamespace(
                extract_search_intent=AsyncMock(return_value={}),
                generate_solution=AsyncMock(side_effect=[
                    {"sources": []},
                    _payload(asset.id, original.id, quote, quote).model_dump(mode="json"),
                ]),
                last_run=None,
            )
            monkeypatch.setattr(solution_pipeline, "get_session_factory", lambda: factory)
            await solution_pipeline.run_solution_pipeline(live_run.id, workspace, engine, embedding)
            await session.refresh(live_run)
            assert live_run.status.value == "completed", live_run.error_code
            assert engine.generate_solution.await_count == 2
            assert (
                "output_repair" in engine.generate_solution.await_args.args[0]["external_context"]
            )
            assert engine.generate_solution.await_args.args[1]["capabilities"][0][
                "asset_id"
            ] == str(asset.id)
            ledger = await FactLedgerService(session, workspace).build_ledger(live_run.id)
            assert ledger.facts[0].matrix_origin["item_id"] == str(item.id)
            assert live_run.result["capability_composition"][0]["matrix_claim_id"] == "sla"
    finally:
        await db.dispose()


async def _start_run(session, workspace, user_id, profile_id, matrix_id=None):
    service = SessionService(session, workspace, user_id)
    chat = await service.create(profile_id, "E2E")
    return await service.create_turn(chat.id, "Verify SLA", response_matrix_id=matrix_id)


async def _claims(session, run):
    from sqlalchemy import select

    from app.db.models import ClaimRecord
    return (await session.scalars(select(ClaimRecord).where(
        ClaimRecord.solution_run_id == run.id,
        ClaimRecord.candidate_version == run.result_version,
    ))).all()


def _payload(asset_id, source_id, quote, claim_text):
    pair = {"asset_id": str(asset_id), "source_id": str(source_id)}
    return SolutionV2Payload.model_validate(
        {
            "schema_version": "solution-v2",
            "solution": {
                "capability_composition": [
                    {"text": claim_text, "boundary": "enterprise_capability", **pair}
                ],
                "sources": [{"title": "Synthetic SLA", **pair}],
                "pending_confirmations": [
                    {"text": "Confirm rollout window", "boundary": "pending_confirmation"}
                ],
            },
            "claims": [
                {
                    "claim_id": "sla",
                    "section": "capability_composition",
                    "text": claim_text,
                    "claim_type": "enterprise_capability",
                    "boundary": "enterprise_capability",
                    "risk_level": "high",
                    "verification_status": "entailed",
                    "evidence_refs": ["sla/ref"],
                }
            ],
            "evidence": [
                {
                    "evidence_key": "sla/ref",
                    **pair,
                    "quote": quote,
                    "source_version": "1",
                    "reviewed_version": "1",
                    "location": {"kind": "source_quote", "path": "content"},
                }
            ],
            "claim_evidence_links": [
                {
                    "claim_id": "sla",
                    "evidence_key": "sla/ref",
                    "label": "entailed",
                    "verifier_version": "test",
                }
            ],
            "quality_attempts": [{"attempt": 1, "candidate_version": 1, "quality_report": {}}],
            "verifier_version": "test",
            "recommended_action": "release",
        }
    )


@pytest.mark.skipif(not DATABASE, reason="TEST_DATABASE_URL is not configured")
@pytest.mark.asyncio
async def test_scan_coverage_threads_through_worker_and_versioned_ack(monkeypatch, tmp_path):
    from test_tender_parse_worker import mixed_pdf_bytes

    from app.core.config import settings
    from app.db.models import WorkflowTask
    from app.services import tender_task_worker

    db = create_async_engine(DATABASE)
    factory = async_sessionmaker(db, expire_on_commit=False, autoflush=False)
    workspace = uuid.uuid4()
    monkeypatch.setattr(settings, "tender_storage_root", tmp_path)
    monkeypatch.setattr(tender_task_worker, "get_session_factory", lambda: factory)
    try:
        async with factory() as session:
            user = User(workspace_id=workspace, feishu_user_id=str(uuid.uuid4()), name="Test")
            session.add(user)
            await session.commit()
            service = TenderService(session, workspace, user.id)
            tender, artifact = await service.create_uploaded_tender(
                title="Mixed PDF", customer_profile_id=None, payload=mixed_pdf_bytes(),
                filename="mixed.pdf", mime_type="application/pdf",
            )
            task = await service.queue_parse(tender.id, artifact.id)
            await tender_task_worker.run_tender_parse_task(task.id, workspace, tender.id)
            await session.refresh(task)
            await session.refresh(tender)
            assert isinstance(task, WorkflowTask)
            assert task.payload["unreadable_pages"] == [2]
            assert task.payload["coverage_status"] == "partial"
            coverage = await service.parse_coverage(tender)
            assert coverage["unreadable_pages"] == [2]
            assert coverage["page_count"] == 3
            assert not coverage["acknowledged"]
            requirements = await service.list_requirements(tender.id)
            assert [item.source_location["page"] for item in requirements] == [1, 3]
            with pytest.raises(AppError) as blocked:
                await service.confirm_requirement(
                    tender.id, requirements[0].id, requirements[0].version
                )
            assert blocked.value.status_code == 409
            await service.acknowledge_parse_coverage(
                tender.id, uuid.UUID(coverage["parse_version_id"])
            )
            await service.confirm_requirement(
                tender.id, requirements[0].id, requirements[0].version
            )
            await service.queue_parse(tender.id, artifact.id, reparse=True)
            await tender_task_worker.run_tender_parse_task(task.id, workspace, tender.id)
            await session.refresh(tender)
            new_coverage = await service.parse_coverage(tender)
            assert new_coverage["parse_version_id"] != coverage["parse_version_id"]
            assert not new_coverage["acknowledged"]
    finally:
        await db.dispose()
