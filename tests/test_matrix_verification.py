import asyncio
import hashlib
import os
import uuid
from types import SimpleNamespace

import pytest

from app.services.matrix_verification import (
    qualitative_points,
    verify_qualitative_with_model,
    verify_requirement,
)
from app.services.retrieval_service import RetrievalService, is_administrative_clause, search_terms


def source(text):
    return SimpleNamespace(id=uuid.uuid4(), content=text, content_version=1)


def test_availability_monitoring_cannot_prove_sla():
    result = verify_requirement(
        "系统可用率至少 99.99%", 1, [({"id": "monitor"}, source("支持监控可用率。"))]
    )
    assert result.state == "insufficient"
    assert result.requirement.value == "99.99"
    assert result.evidence[0].outcome == "missing_value"
    assert result.evidence[0].value is None


@pytest.mark.parametrize(
    ("secondary_evidence", "expected_state"),
    [("<=200", "supported"), ("<100", "conflicting")],
)
def test_numeric_limits_only_conflict_when_incompatible(secondary_evidence, expected_state):
    requirement = "支持并发用户数>=100"
    candidates = [
        ({"id": "measured"}, source("支持并发用户数=150。")),
        ({"id": "bound"}, source(f"支持并发用户数{secondary_evidence}。")),
    ]
    assert verify_requirement(requirement, 1, candidates).state == expected_state


def test_redo_log_default_is_distinct_from_recommended_maximum():
    original = "# 单个 redo log 文件大小，单位 MiB，默认值 64，建议该值不超过 128。"
    candidates = [({"id": "documentation"}, source(original))]
    result = verify_requirement("TiDB 单个 redo log 文件大小默认值为 64 MiB。", 1, candidates)
    assert result.state == "supported"
    assert result.evidence[0].value == "64"
    assert result.evidence[0].unit == "MiB"
    assert result.evidence[0].quote == original.rstrip("。")
    assert (
        verify_requirement("TiDB 单个 redo log 文件大小默认值为 128 MiB。", 1, candidates).state
        == "insufficient"
    )
    assert (
        verify_requirement("TiDB 单个 redo log 文件大小默认值为 64 MB。", 1, candidates).state
        == "insufficient"
    )


def test_recovery_and_strict_comparison_with_duration_conversion():
    candidates = [({"id": "valid"}, source("RPO=0，RTO=30s。"))]
    valid = verify_requirement("RPO 等于 0，RTO 小于 1 分钟", 1, candidates)
    assert valid.state == "supported"
    assert [
        (row.metric, row.requirement.value, row.evidence.value) for row in valid.comparisons
    ] == [
        ("RPO", "0", "0"),
        ("RTO", "60", "30"),
    ]
    boundary = verify_requirement("RPO 等于 0，RTO 小于 30000 毫秒", 1, candidates)
    assert boundary.state == "insufficient"
    assert [row.outcome for row in boundary.comparisons] == ["met", "below_requirement"]
    unknown = verify_requirement("RPO 等于 0，RTO 小于 30s", 1, [
        ({"id": "vague"}, source("RPO 在秒级别，RTO 可以达到分钟级别。")),
    ])
    assert unknown.state == "insufficient"
    assert [row.outcome for row in unknown.comparisons] == ["imprecise", "imprecise"]


def test_recovery_rejects_different_reports_extra_constraints_and_scope():
    separate = [({"id": "one"}, source("RPO=0。")), ({"id": "two"}, source("RTO=15s。"))]
    result = verify_requirement("RPO=0，RTO<1分钟", 1, separate)
    assert result.state == "insufficient"
    assert result.comparisons[-1].metric == "同一证据范围"
    combined = [({"id": "one"}, source("同城场景下 RPO=0，RTO=15s。"))]
    assert verify_requirement("异地场景下 RPO=0，RTO<1分钟", 1, combined).state == "insufficient"
    assert verify_requirement("同城场景下 RPO=0 或 RTO<1分钟", 1, combined).state == "insufficient"
    assert (
        verify_requirement("同城场景下 RPO=0 且 RTO<1分钟 且支持双中心", 1, combined).state
        == "insufficient"
    )
    for invalid in (
        "RPO=0，RTO=15s～70s。",
        "RPO=0，RTO=15s 并非实测。",
        "生产 RPO=0，测试 RTO=15s。",
    ):
        assert (
            verify_requirement("RPO=0，RTO<1分钟", 1, [({"id": "one"}, source(invalid))]).state
            == "insufficient"
        )


@pytest.mark.asyncio
async def test_procedure_and_template_are_not_technical_candidates():
    retrieval = RetrievalService(None, uuid.uuid4())
    assert (
        await retrieval.matrix_candidates(
            "三、开标、评审与确定成交供应商\n9.1 评审小组审查响应文件。", object()
        )
        == []
    )
    assert (
        await retrieval.matrix_candidates(
            "附件五：《实质性要求完全响应承诺书》（参考格式）\n供应商名称（盖章）", object()
        )
        == []
    )
    assert not is_administrative_clause("投标人须知\n系统可用率至少 99.99%。")


def test_sixth_sla_report_is_verified_with_its_exact_quote():
    candidates = [
        ({"id": str(index)}, source("支持监控可用率。")) for index in range(5)
    ]
    report = source("生产环境系统可用率达到 99.99%。")
    candidates.append(({"id": "sla"}, report))
    result = verify_requirement("生产环境系统可用率至少 99.99%", 1, candidates)
    assert result.state == "supported"
    assert result.evidence[0].asset_id == "sla"
    assert result.evidence[0].quote in report.content
    assert result.evidence[0].source_id == str(report.id)
    assert result.evidence[0].quote_sha256


def test_chinese_lexical_terms_include_metric_and_number():
    terms = search_terms("生产环境系统可用率至少 99.99%")
    assert "用率" in terms
    assert "99.99%" in terms

async def _create_matrix_with_model(
    monkeypatch, model_outputs, *, clause_count=1, evaluation_mode=False, return_matrix=False
):
    from unittest.mock import AsyncMock, Mock

    from app.services import tender_service as module

    source_row = source("支持监控可用率。")
    candidate = {
        "id": str(uuid.uuid4()), "type": "capability", "source_id": str(source_row.id),
        "source_version": 1, "data": {"name": "监控"},
    }
    session = SimpleNamespace(
        add=Mock(), flush=AsyncMock(), commit=AsyncMock(), refresh=AsyncMock(),
    )
    service = module.TenderService(session, uuid.uuid4(), uuid.uuid4())
    service.get_tender = AsyncMock(return_value=SimpleNamespace(source_mime_type=None))
    service.list_requirements = AsyncMock(return_value=[
        SimpleNamespace(id=uuid.uuid4(), requirement_text="系统可用率至少 99.99%", version=1)
        for _ in range(clause_count)
    ])
    service._load_internal_evidence = AsyncMock(return_value=[])
    service._sources_for_candidates = AsyncMock(return_value=[(candidate, source_row)])
    monkeypatch.setattr(
        module.RetrievalService, "matrix_candidates", AsyncMock(return_value=[candidate])
    )
    engine = SimpleNamespace(extract_matrix_evidence=AsyncMock(side_effect=model_outputs))
    matrix = await service.create_matrix(
        uuid.uuid4(), [], [], None, ai_engine=engine, evaluation_mode=evaluation_mode
    )
    if return_matrix:
        session.commit.assert_awaited_once()
        return matrix, engine
    item = next(
        call.args[0] for call in session.add.call_args_list
        if isinstance(call.args[0], module.ResponseMatrixItem)
    )
    return item, engine


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed", [
    {"statements": []},
    {"statements": [{"index": 0, "quote": "支持监控可用率", "value": "99.99"}]},
    {"statements": [{"index": 0, "quote": "", "value": None}]},
])
async def test_matrix_creation_repairs_invalid_model_excerpts(monkeypatch, malformed):
    item, engine = await _create_matrix_with_model(monkeypatch, [
        malformed,
        {"statements": [{"index": 0, "quote": "支持监控可用率", "value": None}]},
    ])
    assert engine.extract_matrix_evidence.await_count == 2
    assert "statements" in engine.extract_matrix_evidence.await_args.args[2]
    assert item.verification["state"] == "insufficient"
    assert item.verification["evidence"][0]["value"] is None


def test_concurrency_test_environment_does_not_meet_production_threshold():
    result = verify_requirement(
        "生产环境至少 10 万并发", 1,
        [({"id": "low"}, source("测试环境达到 1 万并发。"))],
    )
    assert result.state == "insufficient"
    assert result.requirement.value == "100000"
    assert result.evidence[0].value == "10000"
    assert result.evidence[0].outcome == "scope_mismatch"


@pytest.mark.asyncio
async def test_model_excerpt_limit_and_no_evidence_short_circuit():
    from app.services.matrix_verification import verify_with_model

    class Engine:
        calls = []

        async def extract_matrix_evidence(self, requirement, excerpts, feedback):
            self.calls.append(excerpts)
            return {"statements": [{**excerpts[0], "value": None}]}

    engine = Engine()
    query = "系统可用率至少 99.99%"
    await verify_with_model(engine, verify_requirement(query, 1, []))
    assert engine.calls == []
    rows = [({"id": str(i)}, source("支持监控可用率" + "并记录指标" * 90)) for i in range(9)]
    result = await verify_with_model(engine, verify_requirement(query, 1, rows))
    assert result.model_check == "validated"
    assert len(engine.calls[0]) == 5
    assert all(len(item["quote"]) <= 400 for item in engine.calls[0])



@pytest.mark.asyncio
async def test_evaluation_cap_and_budget_stop_keep_completed_rows(monkeypatch):
    from app.ai.token_budget import BudgetExceededError

    response = {"statements": [{"index": 0, "quote": "支持监控可用率", "value": None}]}
    capped, capped_engine = await _create_matrix_with_model(
        monkeypatch, [response] * 20, clause_count=23, evaluation_mode=True, return_matrix=True
    )
    assert capped_engine.extract_matrix_evidence.await_count == 20
    assert capped.evidence_snapshot["processing"] == {
        "total": 23, "selected": 20, "processed": 20,
        "evaluation_mode": True, "stop_reason": None,
    }
    stopped, stopped_engine = await _create_matrix_with_model(
        monkeypatch, [response, BudgetExceededError("exhausted")],
        clause_count=23, evaluation_mode=True, return_matrix=True,
    )
    assert stopped.status == "budget_exceeded"
    assert stopped_engine.extract_matrix_evidence.await_count == 2
    assert stopped.evidence_snapshot["processing"]["processed"] == 1
    assert stopped.evidence_snapshot["processing"]["stop_reason"] == "TOKEN_BUDGET_EXCEEDED"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["full", "partial", "heading", "fabricated"])
async def test_qualitative_matrix_requires_direct_evidence_for_every_point(case):
    requirement = "a) 支持多副本；b) 支持基于日志的主备数据同步。"
    replica = "该数据库支持多副本部署，副本能够独立运行。"
    replication = "主备数据同步使用数据库日志并复制到备用实例。"
    text = replica + "\n" + replication
    if case == "heading":
        text = "### 支持多副本部署和主备数据同步\n本文介绍容灾相关功能和基本概念。"
    rows = [({"id": "asset"}, source(text))]

    class Engine:
        async def verify_matrix_capabilities(self, points, excerpts, feedback):
            assert case != "heading"
            initial = next(row for row in excerpts if row["quote"] == replica)
            second = next(row for row in excerpts if row["quote"] == replication)
            if case == "fabricated":
                second = {**second, "quote": "主备数据同步在任何场景都不会丢数据。"}
            return {"checks": [{"point": 0, "evidence": [initial]},
                               {"point": 1, "evidence": [] if case == "partial" else [second]}]}

    points = qualitative_points(requirement)
    assert len(points) == 2
    checked = await verify_qualitative_with_model(
        Engine(), verify_requirement(requirement, 1, rows), rows, points
    )
    assert checked.state == ("supported" if case == "full" else "insufficient")
    if case == "full":
        assert {item.quote_sha256 for item in checked.evidence} == {
            hashlib.sha256(quote.encode()).hexdigest() for quote in (replica, replication)
        }
    else:
        assert not any(entry.outcome == "met" for entry in checked.evidence)


@pytest.mark.parametrize("requirement", [
    "支持生产环境可用率 99.99%", "支持 redo log 默认值 64 MiB", "RPO 等于 0，RTO 小于 30s",
    "支持至少三种 CPU 平台", "支持秒级响应", "支持至多十个会话",
])
def test_quantitative_or_threshold_requirements_never_enter_capability_model(requirement):
    assert not qualitative_points(requirement)


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="isolated PostgreSQL required")
@pytest.mark.asyncio
@pytest.mark.parametrize("limited", [False, True])
async def test_matrix_concurrency_preserves_database_order_and_completed_budget_rows(
    monkeypatch, limited
):
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.ai.token_budget import ACTIVE_TOKEN_BUDGET
    from app.db.database import create_session_factory
    from app.db.models import User
    from app.services import tender_service as module

    db = create_async_engine(os.environ["TEST_DATABASE_URL"])
    workspace = uuid.uuid4()
    original = source("支持监控可用率。")
    candidate = {
        "id": str(uuid.uuid4()),
        "type": "capability",
        "source_id": str(original.id),
        "data": {},
    }
    attempts = []
    completed = []
    readers = []
    ready = asyncio.Event()
    monkeypatch.setenv("MAX_TOKENS_PER_RUN", "1800" if limited else "80000")
    monkeypatch.setattr(module.settings, "matrix_verify_concurrency", 4)

    class Engine:
        async def extract_matrix_evidence(self, requirement, excerpts, feedback):
            attempts.append(requirement)
            if len(attempts) == 4:
                ready.set()
            budget = ACTIVE_TOKEN_BUDGET.get()
            reserved = budget.reserve([requirement], 10)
            await asyncio.wait_for(ready.wait(), timeout=10)
            await asyncio.sleep((8 - int(requirement[0])) * 0.005)
            budget.settle(reserved, {"usage": {"prompt_tokens": 10, "completion_tokens": 5}})
            completed.append(requirement)
            return {"statements": [{**excerpts[0], "value": None}]}

    async def inputs(service, text, evidence, provider):
        if len(readers) < 4:
            readers.append(service.session)
        assert await service.session.scalar(select(1)) == 1
        return [candidate], [(candidate, original)]

    monkeypatch.setattr(module.TenderService, "_matrix_inputs", inputs)
    try:
        async with create_session_factory(db)() as writer:
            user = User(
                workspace_id=workspace, name="matrix concurrency", feishu_user_id=str(workspace)
            )
            writer.add(user)
            await writer.commit()
            service = module.TenderService(writer, workspace, user.id)
            lines = [f"{i} 系统可用率至少 99.99%" for i in range(8)]
            tender = await service.create_tender(
                title="Matrix concurrent",
                customer_profile_id=None,
                pasted_text="\n".join(lines),
                content_base64=None,
                filename=None,
                mime_type=None,
            )
            matrix = await service.create_matrix(tender.id, [], [], None, ai_engine=Engine())
            _, rows = await service.list_matrix_items(matrix.id)
            assert len(set(readers)) == 4 and writer not in readers
            assert [requirement.requirement_text for _, requirement in rows] == [
                line for line in lines if line in completed
            ]
            assert len(rows) == len(completed) == (3 if limited else 8)
            assert len(attempts) == (4 if limited else 8)
            assert matrix.status == ("budget_exceeded" if limited else "draft")
            assert matrix.evidence_snapshot["resource_usage"]["provider_requests"] == len(completed)
            assert matrix.evidence_snapshot["processing"]["stop_reason"] == (
                "TOKEN_BUDGET_EXCEEDED" if limited else None
            )
    finally:
        await db.dispose()
