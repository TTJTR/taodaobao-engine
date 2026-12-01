"""Run the three-clause TiDB acceptance case using real providers on an isolated local DB."""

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
from app.db.models import SolutionRun, Source, User
from app.services.durable_worker import run_worker
from app.services.fact_ledger_service import FactLedgerService
from app.services.model_connection_service import workspace_ai_engine
from app.services.profile_service import CustomerProfileService
from app.services.session_service import SessionService
from app.services.tender_service import TenderService

OUTPUT = Path("artifacts/final_tender_closure")
CLAUSES = [
    "TiDB 单个 redo log 文件大小默认值为 64 MiB。",
    "系统可用率至少 99.99%。",
    "法定代表人授权委托书须由代理人签字后单独装订。",
]


def save(data):
    (OUTPUT / "run.json").write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf8")


async def main():
    database = urlsplit(settings.database_url or "")
    assert database.hostname == "127.0.0.1" and database.path.startswith("/final_e2e_")
    chat = BailianSettings.from_env(Path(".env"))
    embedding = BailianEmbeddingSettings.from_env(Path(".env"))
    assert chat.chat_model == "qwen3.8-max-0902"
    assert embedding.model == "qwen3.7-text-embedding-flash"
    OUTPUT.mkdir(parents=True, exist_ok=True)
    state = {"chat_model": chat.chat_model, "embedding_model": embedding.model}
    factory = get_session_factory()
    workspace = settings.local_workspace_id
    async with factory() as db:
        user = await db.scalar(select(User).where(User.workspace_id == workspace).order_by(User.created_at).limit(1))
        assert user
        profile_service = CustomerProfileService(db, workspace, user.id)
        profile, _ = await profile_service.create("TiDB 公开技术资料验收")
        await profile_service.update(profile.id, customer_name=None, source_ids=None, profile_data={
            "industry": "数据库技术评估",
            "goals": ["仅核验公开 TiDB 技术文档的产品配置"],
            "profile_summary": "隔离评测，公开产品配置仅供技术评估，不代表任何投标方履约或可用率承诺。",
        })
        await profile_service.confirm(profile.id)
        tender_service = TenderService(db, workspace, user.id)
        tender = await tender_service.create_tender(
            title="TiDB 三条要求 · 正反同框验收", customer_profile_id=profile.id,
            pasted_text="\n".join(CLAUSES), content_base64=None, filename=None, mime_type=None,
        )
        state["tender"] = tender.id
        save(state)
        engine = await workspace_ai_engine(db, workspace)
        started = time.perf_counter()
        matrix = await tender_service.create_matrix(
            tender.id, [], [], None, embedding_provider=BailianEmbeddingProvider(embedding), ai_engine=engine,
        )
        _, rows = await tender_service.list_matrix_items(matrix.id)
        state.update(matrix=matrix.id, matrix_seconds=round(time.perf_counter() - started, 3),
                     matrix_usage=matrix.evidence_snapshot.get("resource_usage"), rows=[
                         {"id": item.id, "clause": requirement.requirement_text, "verification": item.verification}
                         for item, requirement in rows
                     ])
        save(state)
        print("MATRIX", [(row["verification"]["state"], row["verification"]["model_check"]) for row in state["rows"]], flush=True)
        assert [entry["verification"]["state"] for entry in state["rows"]] == ["supported", "insufficient", "no_evidence"]
        item = rows[0][0]
        origin = next(entry for entry in item.verification["evidence"] if entry["outcome"] == "met")
        quote = origin["quote"]
        original = await db.get(Source, uuid.UUID(origin["source_id"]))
        assert quote in original.content and hashlib.sha256(quote.encode()).hexdigest() == origin["quote_sha256"]
        await tender_service.review_item(matrix.id, item.id, "approve", "复核 TiDB 官方原文与适用范围",
                                         item.version, quote)
        _, reviewed = await tender_service.list_matrix_items(matrix.id)
        (OUTPUT / "response_matrix.csv").write_text(_matrix_csv(reviewed), encoding="utf8")

        sessions = SessionService(db, workspace, user.id)
        session = await sessions.create(profile.id, "TiDB 公开配置 · 正向溯源验收")
        question = (
            "生成正式的 TiDB 公开配置核对方案。能力组合必须逐字复制这一条经响应矩阵批准的原文"
            "（包括注释符号与标点），引用匹配的 asset_id 和 source_id：\n" + quote +
            "\n这是产品配置及建议范围。可用率条款只能记为待补证据，授权委托要求交由人工核对。"
        )
        _, run = await sessions.create_turn(session.id, question, response_matrix_id=matrix.id)
        state.update(chat=session.id, solution=run.id, quote=quote, quote_sha256=origin["quote_sha256"])
        save(state)

    started = time.perf_counter()
    await run_worker(once=True)
    async with factory() as db:
        run = await db.get(SolutionRun, run.id)
        ledger = await FactLedgerService(db, workspace).build_ledger(run.id)
        state.update(solution_status=run.status.value, solution_error=run.error_code,
                     solution_seconds=round(time.perf_counter() - started, 3),
                     solution_usage=(run.retrieval_snapshot or {}).get("resource_usage"),
                     result=run.result, facts=[fact.model_dump(mode="json") for fact in ledger.facts])
        save(state)
        print("SOLUTION", run.status.value, run.error_code, "FACTS", len(ledger.facts), flush=True)
        assert run.status.value == "completed"
        assert any(fact["matrix_origin"] and fact["matrix_origin"]["slice"]["quote"] == quote for fact in state["facts"])


if __name__ == "__main__":
    asyncio.run(main())
