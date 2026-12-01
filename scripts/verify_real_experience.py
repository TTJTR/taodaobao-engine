"""Import and approve a public long document using the real Bailian providers."""

import asyncio,hashlib,json,os,time,uuid
from pathlib import Path
from urllib.parse import urlparse
from sqlalchemy import select
from app.ai.embedding import BailianEmbeddingProvider,BailianEmbeddingSettings
from app.ai.model_client import BailianSettings
from app.ai.token_budget import ACTIVE_TOKEN_BUDGET,TokenBudget
from app.core.config import settings
from app.db.database import get_session_factory
from app.db.models import Experience,Job,SourcePurpose,User
from app.services.asset_service import ExperienceService
from app.services.job_runner import run_source_job,source_chunks
from app.services.model_connection_service import workspace_ai_engine
from app.services.source_service import SourceService

async def main():
    db = urlparse(settings.database_url or '')
    assert db.hostname in {'127.0.0.1', 'localhost'} and db.path.startswith('/knowledge_eval_')
    Path('artifacts/knowledge_sources').mkdir(parents=True, exist_ok=True)
    chat=BailianSettings.from_env(Path(".env"))
    embed=BailianEmbeddingSettings.from_env(Path(".env"))
    assert chat.chat_model=="qwen3.8-max-0902"
    assert embed.model=="qwen3.7-text-embedding-flash"
    original=Path("eval_fixtures/real_public/knowledge/dr-secondary-cluster.md").read_bytes()
    text=original.decode("utf8")
    needle="默认 1000，建议范围 500-2000"
    reason="否则就无法保证备用集群的事务完整性"
    assert text.index(needle)>4000 and text.index(reason)>4000
    workspace=settings.local_workspace_id
    started=time.perf_counter()
    factory=get_session_factory()
    async with factory() as db:
        user=User(workspace_id=workspace,feishu_user_id="knowledge-eval-runner-"+uuid.uuid4().hex,name="独立资料验收员")
        db.add(user)
        await db.commit()
        imported=await SourceService(db,workspace,user.id).import_text(title="TiDB 主备集群容灾 · 真模型复核",
            content=text,purpose=SourcePurpose.EXPERIENCE,customer_profile_id=None)
        engine=await workspace_ai_engine(db,workspace)
        budget=TokenBudget(50000)
        token=ACTIVE_TOKEN_BUDGET.set(budget)
        out={"chat":chat.chat_model,"embedding":embed.model,"source_id":str(imported.source.id),"job_id":str(imported.job.id),
           "length":len(text),"sha256":hashlib.sha256(original).hexdigest(),"chunks":[len(chunk) for chunk in source_chunks(text)]}
        dest=Path("artifacts/knowledge_sources/real_experience.json")
        try:
            await run_source_job(imported.job.id,imported.source.id,workspace,None,engine)
            await db.refresh(imported.job)
            out.update(job_status=imported.job.status.value,error=imported.job.error_summary)
            assert imported.job.status.value=="completed",out
            asset=(await db.scalars(select(Experience).where(Experience.source_id==imported.source.id))).one()
            out.update(asset_id=str(asset.id),pending=asset.review_status.value,draft=asset.data)
            for entry in asset.data["source_passages"]:
                assert entry["quote"] in text and hashlib.sha256(entry["quote"].encode("utf8")).hexdigest()==entry["quote_sha256"]
            assert asset.data["source_quote"] in text
            assert asset.data["source_quote_sha256"]==hashlib.sha256(asset.data["source_quote"].encode("utf8")).hexdigest()
            assert any(needle in entry["quote"] for entry in asset.data["source_passages"])
            assert any(reason in entry["quote"] for entry in asset.data["source_passages"])
            out["late_offsets"]=[text.index(needle),text.index(reason)]
            service=ExperienceService(db,workspace,user.id,BailianEmbeddingProvider(embed))
            approved=await service.review(asset.id,"approve","人工复核公开原文逐字摘录与哈希，评测环境放行")
            assert approved.embedding_ready and len(approved.embedding)==1024
            out.update(approved=approved.review_status.value,embedding_dimension=len(approved.embedding),
                       embedding_ready=approved.embedding_ready,source_version=approved.source_version_at_review)
        finally:
            ACTIVE_TOKEN_BUDGET.reset(token)
            out.update(seconds=round(time.perf_counter()-started,3),usage=budget.resource_usage())
            dest.write_text(json.dumps(out,ensure_ascii=False,indent=2),encoding="utf8")
            print({k:v for k,v in out.items() if k!="draft"},flush=True)

asyncio.run(main())
