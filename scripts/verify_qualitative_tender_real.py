"""Reproduce the 20-row real-provider matrix on the isolated public TiDB data."""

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
from app.db.models import Source, TenderDocument, User
from app.services.model_connection_service import workspace_ai_engine
from app.services.profile_service import CustomerProfileService
from app.services.tender_service import TenderService

OUT = Path("artifacts/qualitative_tender_eval")


async def main():
    url = urlsplit(settings.database_url or "")
    assert url.hostname == "127.0.0.1" and url.path.startswith("/atomic_eval_")
    assert settings.phase2_eval_mode and settings.matrix_verify_concurrency == 4
    embedding = BailianEmbeddingSettings.from_env(Path(".env"))
    chat = BailianSettings.from_env(Path(".env"))
    assert embedding.model == "qwen3.7-text-embedding-flash" and chat.chat_model == "qwen3.8-max-0902"
    original = json.loads(Path("artifacts/atomic_tender_eval/database.json").read_text(encoding="utf8"))
    workspace = settings.local_workspace_id
    async with get_session_factory()() as db:
        user = await db.scalar(select(User).where(User.workspace_id == workspace).order_by(User.created_at))
        tender = await db.get(TenderDocument, uuid.UUID(original["tender"]))
        assert tender.workspace_id == workspace
        if tender.customer_profile_id is None:
            service = CustomerProfileService(db, workspace, user.id)
            profile, _ = await service.create("数据库公开标准 · 定性复核")
            await service.update(profile.id, customer_name=None, source_ids=None, profile_data={
                "profile_summary": "对照公开 TiDB 原文与数据库采购技术要求。只引用已审批原文，不作真实投标承诺。",
                "goals": ["核对已公开的产品功能及适用范围"],
            })
            await service.confirm(profile.id)
            tender.customer_profile_id = profile.id
            await db.commit()
        service = TenderService(db, workspace, user.id)
        requirements = await service.list_requirements(tender.id)
        selected = [req for req in requirements if req.source_location.get("page") in {9, 10}
                    and req.source_location.get("table_row") in range(76, 96)]
        assert [req.source_location["table_row"] for req in selected] == list(range(76, 96))
        engine = await workspace_ai_engine(db, workspace)
        started = time.perf_counter()
        matrix = await service.create_matrix(tender.id, [], [], None,
            embedding_provider=BailianEmbeddingProvider(embedding), ai_engine=engine,
            evaluation_mode=True, evaluation_requirement_ids={req.id for req in selected})
        elapsed = round(time.perf_counter() - started, 3)
        _, rows = await service.list_matrix_items(matrix.id)
        values = []
        for item, req in rows:
            verification = item.verification
            titles = {}
            for entry in verification["evidence"]:
                source = await db.get(Source, uuid.UUID(entry["source_id"]))
                assert source is not None
                assert entry["quote"] in source.content
                assert hashlib.sha256(entry["quote"].encode()).hexdigest() == entry["quote_sha256"]
                titles[str(source.id)] = source.title
            values.append({"id": item.id, "number": req.source_location["table_row"], "clause": req.requirement_text,
                           "version": item.version, "verification": verification, "sources": titles})
        OUT.mkdir(parents=True, exist_ok=True)
        data = {"tender": tender.id, "matrix": matrix.id, "workspace": workspace, "profile": tender.customer_profile_id,
                "seconds": elapsed, "status": matrix.status, "processing": matrix.evidence_snapshot["processing"],
                "usage": matrix.evidence_snapshot["resource_usage"], "rows": values}
        (OUT / "matrix.json").write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf8")
        (OUT / "matrix.csv").write_text(_matrix_csv(rows), encoding="utf8")
        print(elapsed, [(row["number"], row["verification"]["state"]) for row in values], flush=True)
        assert len(values) == 20 and matrix.status == "draft"
        assert all(row["verification"]["state"] in {"insufficient", "no_evidence"}
                   for row in values if row["number"] in {83, 85, 86, 93, 94, 95})
        assert any(row["verification"]["state"] == "supported" for row in values)


if __name__ == "__main__":
    asyncio.run(main())
