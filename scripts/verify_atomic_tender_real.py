"""Run the targeted public-PDF and compound recovery acceptance against real providers."""

import argparse
import asyncio
import hashlib
import json
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import select

from app.ai.embedding import BailianEmbeddingProvider, BailianEmbeddingSettings
from app.ai.model_client import BailianSettings
from app.api.v1.routes.tenders import _matrix_csv
from app.core.config import settings
from app.db.database import get_session_factory
from app.db.models import (
    Capability, ResponseMatrix, ReviewStatus, SolutionRun, Source, SourcePurpose,
    SourceStatus, SourceType, TenderDocument, User,
)
from app.services.asset_service import CapabilityService
from app.services.durable_worker import run_worker
from app.services.fact_ledger_service import FactLedgerService
from app.services.model_connection_service import workspace_ai_engine
from app.services.profile_service import CustomerProfileService
from app.services.retrieval_service import is_administrative_clause
from app.services.session_service import SessionService
from app.services.tender_service import TenderService, _persist_tender_artifact, _safe_upload_filename
from app.services.tender_task_worker import run_tender_parse_task

OUT = Path("artifacts/atomic_tender_eval")
TENDERS = Path("eval_fixtures/real_public/tenders")
SAMPLE = "RPO=0，RTO=15s"


def save(name, data):
    (OUT / f"{name}.json").write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf8")


async def public_case(name, embed):
    workspace = settings.local_workspace_id
    filename = ("database-government-procurement-standard-2023.pdf" if name == "database"
                else "工程交易系统配套工具软件信息化服务采购文件.pdf")
    path = TENDERS / filename
    async with get_session_factory()() as db:
        user = await db.scalar(select(User).where(User.workspace_id == workspace).limit(1))
        service = TenderService(db, workspace, user.id)
        started = time.perf_counter()
        payload = path.read_bytes()
        tender, artifact = await service.create_uploaded_tender(title=f"原子条款复测 · {name}",
            customer_profile_id=None, payload=payload, filename=path.name, mime_type="application/pdf")
        # The isolated database snapshot deduplicates files by hash, but its old URIs point at a different run.
        local_copy = _persist_tender_artifact(payload, workspace_id=workspace,
            content_sha256=artifact.content_sha256, filename=_safe_upload_filename(path.name))
        artifact.storage_uri = local_copy.as_uri()
        await db.commit()
        job = await service.queue_parse(tender.id, artifact.id)
        await run_tender_parse_task(job.id, workspace, tender.id)
        await db.refresh(job)
        await db.refresh(tender)
        assert job.status.value == "completed", job.error_summary
        rows = await service.list_requirements(tender.id)
        parse_seconds = round(time.perf_counter() - started, 3)
        selected = []
        if name == "database":
            selected = [row for row in rows if row.source_location.get("page") == 10]
            assert [row.source_location.get("table_row") for row in selected] == list(range(82, 96))
            assert selected[-1].source_location.get("pages") == [10, 11]
            assert "JDBC规范的数据库接口" in selected[-1].requirement_text
        else:
            selected = [row for row in rows if row.source_location.get("page") in {6, 25}]
            assert {row.source_location["page"] for row in selected} == {6, 25}
            assert all(is_administrative_clause(row.requirement_text) for row in selected)
            selected.extend(row for row in rows if row.source_location.get("page") in {12, 13, 14}
                            and not is_administrative_clause(row.requirement_text))
            selected = selected[:12]
        engine = await workspace_ai_engine(db, workspace)
        started = time.perf_counter()
        matrix = await service.create_matrix(tender.id, [], [], None, embedding_provider=embed, ai_engine=engine,
            evaluation_mode=True, evaluation_requirement_ids={row.id for row in selected})
        _, results = await service.list_matrix_items(matrix.id)
        values = [{"id": item.id, "location": row.source_location, "clause": row.requirement_text,
                   "verification": item.verification} for item, row in results]
        if name == "nanjing":
            assert all(row["verification"]["state"] == "no_evidence" and
                       row["verification"]["model_check"] == "not_requested"
                       for row in values if row["location"]["page"] in {6, 25})
        if name == "database":
            compared = next(row for row in values if row["location"]["table_row"] == 83)
            assert compared["verification"]["state"] == "insufficient"
            metrics = {row["metric"]: row for row in compared["verification"]["comparisons"]}
            for name_of_metric, expected, wording in (("RPO", "0", "秒级别"), ("RTO", "30", "分钟级别")):
                comparison = metrics[name_of_metric]
                assert comparison["requirement"]["value"] == expected and comparison["outcome"] == "imprecise"
                assert wording in comparison["evidence"]["quote"]
        save(name, {"tender": tender.id, "matrix": matrix.id, "source_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "parse_seconds": parse_seconds, "parsed": len(rows), "parse_job": job.payload,
                    "matrix_seconds": round(time.perf_counter() - started, 3), "matrix_usage": matrix.evidence_snapshot,
                    "rows": values})
        (OUT / f"{name}.csv").write_text(_matrix_csv(results), encoding="utf8")
        print(name, "parsed", len(rows), "matrix", len(values), flush=True)


async def isolated_case(embed):
    workspace = uuid.uuid4()
    factory = get_session_factory()
    async with factory() as db:
        user = User(workspace_id=workspace, name="隔离评测", feishu_user_id=str(workspace))
        db.add(user)
        await db.commit()
        source = Source(workspace_id=workspace, imported_by_id=user.id, type=SourceType.PASTED_TEXT,
            purpose=SourcePurpose.CAPABILITY, title="隔离构造的恢复测量记录", content=SAMPLE + "。",
            status=SourceStatus.PENDING_REVIEW)
        db.add(source)
        await db.flush()
        asset = Capability(workspace_id=workspace, source_id=source.id, review_status=ReviewStatus.PENDING_REVIEW,
            data={"name": "恢复能力 RPO RTO", "description": SAMPLE, "inputs": ["隔离故障"],
                  "outputs": ["恢复测量"], "limitations": ["仅用于隔离回归"], "source_quote": SAMPLE})
        db.add(asset)
        await db.commit()
        await CapabilityService(db, workspace, user.id, embed).review(asset.id, "approve", "隔离回归材料")
        profiles = CustomerProfileService(db, workspace, user.id)
        profile, _ = await profiles.create("隔离恢复指标核验")
        await profiles.update(profile.id, customer_name=None, source_ids=None,
            profile_data={"profile_summary": "隔离复合指标回归，只引用该实验记录。", "goals": ["核验 RPO 与 RTO"]})
        await profiles.confirm(profile.id)
        tender_service = TenderService(db, workspace, user.id)
        tender = await tender_service.create_tender(title="复合指标正反同框", customer_profile_id=profile.id,
            pasted_text="RPO 等于 0，RTO 小于 1 分钟。\nRPO 等于 0，RTO 小于 10s。",
            content_base64=None, filename=None, mime_type=None)
        engine = await workspace_ai_engine(db, workspace)
        matrix = await tender_service.create_matrix(tender.id, [], [], None,
            embedding_provider=embed, ai_engine=engine, evaluation_mode=True)
        _, rows = await tender_service.list_matrix_items(matrix.id)
        data = {"matrix": matrix.id, "sample_kind": "synthetic isolated fixture",
                "matrix_usage": matrix.evidence_snapshot, "verifications": [item.verification for item, _ in rows]}
        save("isolated", data)
        assert [item.verification["state"] for item, _ in rows] == ["supported", "insufficient"]
        item = rows[0][0]
        await tender_service.review_item(matrix.id, item.id, "approve", "按隔离原文审批", item.version, SAMPLE)
    await isolated_solution(data)


async def isolated_solution(data):
    factory = get_session_factory()
    origin = next(entry for entry in data["verifications"][0]["evidence"] if entry["outcome"] == "met")
    approved_line = {"text": origin["quote"], "boundary": "enterprise_capability",
                     "asset_id": origin["asset_id"], "source_id": origin["source_id"]}
    async with factory() as db:
        matrix = await db.get(ResponseMatrix, uuid.UUID(str(data["matrix"])))
        workspace = matrix.workspace_id
        assert workspace != settings.local_workspace_id
        tender = await db.get(TenderDocument, matrix.tender_id)
        sessions = SessionService(db, workspace, matrix.created_by_id)
        chat = await sessions.create(tender.customer_profile_id, "复合指标溯源")
        _, solution = await sessions.create_turn(chat.id,
            "生成隔离故障的正式恢复核验方案。在 capability_composition 数组放入下面这条经矩阵审批的原文证据。"
            "将 JSON 对象原样复制，text 字段完整保留，不添加前缀、后缀、句号或换算。不代表实际生产 SLA。\n"
            + json.dumps(approved_line, ensure_ascii=False) + "\n10s 条款留作待补证据。", response_matrix_id=matrix.id)
    start = time.perf_counter()
    await run_worker(once=True)
    async with factory() as db:
        result = await db.get(SolutionRun, solution.id)
        ledger = await FactLedgerService(db, workspace).build_ledger(result.id)
        data.update(status=result.status.value, error=result.error_code, seconds=round(time.perf_counter() - start, 3),
                    usage=(result.retrieval_snapshot or {}).get("resource_usage"), solution=result.id, result=result.result,
                    facts=[fact.model_dump(mode="json") for fact in ledger.facts])
        save("isolated", data)
        assert result.status.value == "completed" and len(ledger.facts) == 1, data
        evidence = ledger.facts[0].matrix_origin["slice"]
        assert evidence["quote"] == SAMPLE
        assert hashlib.sha256(SAMPLE.encode()).hexdigest() == evidence["quote_sha256"]
        assert str(ledger.facts[0].matrix_origin["matrix_id"]) == str(data["matrix"])
        print("compound solution", result.status.value, "facts", len(ledger.facts), flush=True)


async def main(cases):
    assert urlsplit(settings.database_url or "").hostname == "127.0.0.1"
    assert urlsplit(settings.database_url or "").path.startswith("/atomic_eval_") and settings.phase2_eval_mode
    chat = BailianSettings.from_env(Path(".env"))
    embedding = BailianEmbeddingSettings.from_env(Path(".env"))
    assert chat.chat_model == "qwen3.8-max-0902" and embedding.model == "qwen3.7-text-embedding-flash"
    OUT.mkdir(parents=True, exist_ok=True)
    embed = BailianEmbeddingProvider(embedding)
    async def run_case(case):
        if case == "isolated":
            return await isolated_case(embed)
        if case == "retry-isolated":
            data = json.loads((OUT / "isolated.json").read_text(encoding="utf8"))
            save("isolated_first_attempt", data)
            return await isolated_solution(data)
        return await public_case(case, embed)

    results = await asyncio.gather(*(run_case(case) for case in cases), return_exceptions=True)
    for case, result in zip(cases, results):
        if isinstance(result, Exception):
            print(f"{case} failed: {result}", flush=True)
    for result in results:
        if isinstance(result, Exception):
            raise result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", nargs="*", metavar="CASE", default=["nanjing", "database", "isolated"])
    args = parser.parse_args()
    if set(args.cases) - {"nanjing", "database", "isolated", "retry-isolated"}:
        parser.error("cases must be nanjing, database, isolated or retry-isolated")
    asyncio.run(main(args.cases))
