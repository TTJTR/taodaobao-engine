"""Real HTTP, Chrome and Worker processes with a counted local model HTTP provider."""

import argparse
import asyncio
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import uuid
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import async_playwright, expect
from sqlalchemy import select

from app.core.config import settings
from app.db.database import get_session_factory
from app.db.models import Capability, Experience, SourceChunkCheckpoint, WorkflowTask
from app.services.job_runner import source_chunks
from tests.test_source_files import mixed_source_pdf, source_docx

OUT = Path("artifacts/e2e_screenshots/source_import_closure")
REPORT = Path("artifacts/source_import_closure")
MARKDOWN = Path("eval_fixtures/real_public/knowledge/dr-secondary-cluster.md")


class ModelHandler(BaseHTTPRequestHandler):
    calls = Counter()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.endswith("/embeddings"):
            self.calls["embeddings"] += 1
            data = [{"index": i, "embedding": [1.0] + [0.0] * 1023} for i, _ in enumerate(body["input"])]
            response = {"data": data, "usage": {"total_tokens": 20}}
        else:
            prompt = body["messages"][1]["content"]
            source = re.search(r"资料来源编号：([^\r\n]+)", prompt)[1]
            raw = prompt.split("--- 原文开始 ---\n", 1)[1].rsplit("\n--- 原文结束 ---", 1)[0]
            match = re.search(r"CHUNK_BOUNDARY_[1-4]", raw)
            quote = match[0] if match else next(line.strip() for line in raw.splitlines() if len(line.strip()) > 4)
            self.calls[(source, quote)] += 1
            if "原子能力候选" in prompt:
                result = {"capabilities": [{"name": "隔离能力 " + quote[:45], "description": quote,
                    "inputs": ["输入记录"], "outputs": ["结果记录"], "limitations": "仅作隔离验收", "source_quote": quote}]}
            else:
                result = {"name": "隔离经历 " + quote[:45], "applicable_problem": "核验导入流程",
                          "solution": "使用已存正文复核处理结果", "result": quote, "source_quote": quote}
            response = {"choices": [{"message": {"content": json.dumps(result, ensure_ascii=False)}}],
                        "usage": {"prompt_tokens": 40, "completion_tokens": 25}}
        data = json.dumps(response, ensure_ascii=False).encode("utf8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_):
        pass


def worker_child(pause: bool):
    from app.ai.model_client import BailianChatClient
    from app.cli.worker import main

    if pause:
        generate = BailianChatClient.generate_json

        async def pause_before_third(client, system_prompt, user_prompt):
            if "CHUNK_BOUNDARY_3" in user_prompt:
                Path(os.environ["SOURCE_CHECKPOINT_PAUSE_MARKER"]).write_text("third chunk not yet requested", encoding="utf8")
                await asyncio.Future()
            return await generate(client, system_prompt, user_prompt)

        BailianChatClient.generate_json = pause_before_third
    sys.argv = [sys.argv[0], "--once", "--poll-seconds", "0.1"]
    main()


def start(args, env, log):
    with log.open("wb") as output:
        return subprocess.Popen([sys.executable, *args], env=env, stdout=output, stderr=subprocess.STDOUT)


def stop(process):
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill.exe", "/PID", str(process.pid), "/T", "/F"], check=False, capture_output=True)
    else:
        process.kill()
    process.wait(timeout=10)


async def wait_for(predicate, seconds=20):
    for _ in range(seconds * 10):
        result = await predicate()
        if result:
            return result
        await asyncio.sleep(.1)
    raise AssertionError(f"condition did not become true within {seconds} seconds")


async def checkpoints(source_id):
    async with get_session_factory()() as db:
        return list(await db.scalars(select(SourceChunkCheckpoint).where(
            SourceChunkCheckpoint.source_id == uuid.UUID(source_id)).order_by(SourceChunkCheckpoint.chunk_index)))


async def chaos(context, base, env, directory, purpose):
    text = "\n".join(f"## CHUNK_BOUNDARY_{i}\n" + chr(97 + i) * 1880 for i in range(1, 5))
    assert len(source_chunks(text)) == 4
    response = await context.request.post(base + "/api/v1/sources/import-text",
        headers={"Idempotency-Key": uuid.uuid4().hex}, data={"title": f"Worker recovery {purpose}",
            "content": text, "content_type": "plain_text", "purpose": purpose})
    assert response.status == 202, await response.text()
    accepted = (await response.json())["data"]
    source_id, job_id = accepted["target_id"], accepted["job_id"]
    marker = directory / f"{purpose}-paused.txt"
    marker.unlink(missing_ok=True)
    before = start(["-m", "scripts.verify_source_imports", "--worker-child", "--pause"],
                   {**env, "SOURCE_CHECKPOINT_PAUSE_MARKER": str(marker.resolve())}, directory / f"{purpose}-before.log")
    after = None
    try:
        async def second_checkpoint():
            return marker.exists() and len(await checkpoints(source_id)) == 2

        await wait_for(second_checkpoint)
        assert [row.chunk_index for row in await checkpoints(source_id)] == [1, 2]
        assert sum(ModelHandler.calls[(source_id, f"CHUNK_BOUNDARY_{i}")] for i in range(1, 5)) == 2
        stop(before)

        async def lease_expired():
            from datetime import UTC, datetime
            async with get_session_factory()() as db:
                task = await db.scalar(select(WorkflowTask).where(WorkflowTask.target_id == uuid.UUID(job_id)))
                return task.status.value == "running" and task.lease_expires_at <= datetime.now(UTC)

        await wait_for(lease_expired)
        after = start(["-m", "app.cli.worker", "--once"], env, directory / f"{purpose}-after.log")

        async def completed():
            response = await context.request.get(base + f"/api/v1/jobs/{job_id}")
            assert response.ok
            job = (await response.json())["data"]
            assert job["status"] != "failed", job
            return job["status"] == "completed"

        await wait_for(completed)
        assert [row.chunk_index for row in await checkpoints(source_id)] == [1, 2, 3, 4]
        calls = [ModelHandler.calls[(source_id, f"CHUNK_BOUNDARY_{i}")] for i in range(1, 5)]
        assert calls == [1, 1, 1, 1], calls
        async with get_session_factory()() as db:
            model = Experience if purpose == "experience" else Capability
            assets = list(await db.scalars(select(model).where(model.source_id == uuid.UUID(source_id))))
            task = await db.scalar(select(WorkflowTask).where(WorkflowTask.target_id == uuid.UUID(job_id)))
            assert task.attempt_count == 2 and task.status.value == "completed"
            assert len(assets) == (1 if purpose == "experience" else 4)
            assert len({asset.data["name"] for asset in assets}) == len(assets)
            assert all(asset.review_status.value == "pending_review" and asset.embedding is None for asset in assets)
        return {"purpose": purpose, "workflow_attempts": 2, "calls_by_chunk": calls,
                "drafts": len(assets), "embedding_requests": 0}
    finally:
        stop(before)
        if after is not None:
            stop(after)


async def check_document(context, base, source_id, original, sample, pages=None):
    response = await context.request.get(base + f"/api/v1/sources/{source_id}")
    assert response.ok
    source = (await response.json())["data"]
    info = source["file_info"]
    assert info["file_sha256"] == hashlib.sha256(original).hexdigest()
    assert info["text_sha256"] == hashlib.sha256(source["content"].encode("utf8")).hexdigest()
    assert sample in source["content"] and source["status"] == "pending_review"
    if pages:
        assert info["unreadable_pages"] == pages[0] and info["image_pages"] == pages[1]
    async with get_session_factory()() as db:
        draft = await db.scalar(select(Experience).where(Experience.source_id == uuid.UUID(source_id)))
        assert draft is not None and draft.data["source_passages"]
        for passage in draft.data["source_passages"]:
            assert passage["quote"] in source["content"]
            assert hashlib.sha256(passage["quote"].encode("utf8")).hexdigest() == passage["quote_sha256"]
    return {"filename": info["filename"], "status": source["status"], "file_info": info}


async def main():
    address = urlsplit(settings.database_url or "")
    assert address.hostname == "127.0.0.1" and address.path.startswith("/source_closure_")
    OUT.mkdir(parents=True, exist_ok=True)
    REPORT.mkdir(parents=True, exist_ok=True)
    directory = Path(".local/source-closure")
    directory.mkdir(parents=True, exist_ok=True)
    model = ThreadingHTTPServer(("127.0.0.1", 0), ModelHandler)
    threading.Thread(target=model.serve_forever, daemon=True).start()
    with socket.socket() as address:
        address.bind(("127.0.0.1", 0))
        port = address.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    provider = f"http://127.0.0.1:{model.server_port}/v1"
    env = {**os.environ, "PYTHONUTF8": "1", "APP_ENV": "test", "APP_AUTH_MODE": "local",
           "APP_LOCAL_ADMIN_USERNAME": "source-closure", "APP_LOCAL_ADMIN_PASSWORD": uuid.uuid4().hex,
           "APP_ENABLE_FEISHU": "false", "APP_ENABLE_PUBLIC_INTELLIGENCE": "false", "APP_SOURCE_WORKER_LEASE_SECONDS": "3",
           "APP_INVITATION_REQUIRED": "false", "AI_API_KEY": "local-http-test", "AI_BASE_URL": provider,
           "CHAT_MODEL": "source-checkpoint-test", "MAX_TOKENS_PER_RUN": "80000",
           "EMBEDDING_API_KEY": "local-http-test", "EMBEDDING_BASE_URL": provider,
           "APP_FILE_STORAGE_ROOT": str(directory / "uploads"), "APP_TENDER_STORAGE_ROOT": str(directory / "tenders"),
           "APP_PRESENTATION_EXPORT_DIR": str(directory / "exports")}
    web = start(["-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
                env, directory / "browser-web.log")
    active_worker = None
    errors = []
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome")
            context = await browser.new_context(viewport={"width": 1500, "height": 1000})

            async def server_ready():
                try:
                    return (await context.request.get(base + "/index.html", timeout=1000)).ok
                except Exception:
                    return False

            await wait_for(server_ready)
            login = await context.request.post(base + "/api/v1/auth/local/login",
                headers={"Idempotency-Key": uuid.uuid4().hex}, data={"username": env["APP_LOCAL_ADMIN_USERNAME"],
                      "password": env["APP_LOCAL_ADMIN_PASSWORD"]})
            assert login.ok, await login.text()
            recovery = [await chaos(context, base, env, directory, kind) for kind in ("experience", "capability")]
            page = await context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
            page.on("response", lambda res: errors.append([res.status, res.url]) if res.status >= 400 else None)
            await page.goto(base + "/index.html")
            await page.locator('nav [data-view="documents"]').click()
            await page.get_by_role("button", name="新建导入", exact=False).click()
            await page.get_by_role("button", name="上传本地文件").click()
            pdf = mixed_source_pdf()
            await page.get_by_label("本地文件", exact=True).set_input_files({"name": "混合页核对.pdf",
                                                                         "mimeType": "application/pdf", "buffer": pdf})
            await page.get_by_label("资料标题").fill("混合页 · 资料中心验收")
            async with page.expect_response(lambda r: "/sources/upload?" in r.url) as sent:
                await page.locator('[data-action="confirm-import"]').click()
            response = await sent.value
            assert response.status == 202, await response.text()
            pdf_id = (await response.json())["data"]["target_id"]
            row = page.locator(".data-table tr").filter(has_text="混合页 · 资料中心验收")
            await expect(row).to_contain_text("尚未被后台 Worker 认领", timeout=20000)
            await page.screenshot(path=OUT / "01_waiting_for_worker.png")
            active_worker = start(["-m", "app.cli.worker"], env, directory / "browser-worker.log")
            await expect(row).to_contain_text("待校验", timeout=30000)
            await row.get_by_role("button", name="查看", exact=True).click()
            warning = page.locator(".drawer-body .source-coverage")
            await expect(warning).to_contain_text("第 2 页没有可提取文本")
            await expect(warning).to_contain_text("第 2、3 页检测到图片")
            await page.screenshot(path=OUT / "02_pdf_coverage.png")
            await page.get_by_role("button", name="审核提取结果").click()
            await expect(page.locator(".drawer-head h2")).to_have_text("审核经验")
            await expect(warning).to_contain_text("第 2、3 页检测到图片")
            await page.screenshot(path=OUT / "03_review_coverage.png")
            documents = [await check_document(context, base, pdf_id, pdf, "Measured recovery under load", ([2], [2, 3]))]
            for name, mime, content, sample in (
                (MARKDOWN.name, "text/markdown", MARKDOWN.read_bytes(), "TiCDC"),
                ("复盘.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", source_docx(), "验收结果为逐字保留的原文"),
                ("复盘.txt", "text/plain", "复盘结果保留逐字原文".encode(), "复盘结果保留逐字原文"),
            ):
                from urllib.parse import quote

                response = await context.request.post(base + "/api/v1/sources/upload?purpose=experience",
                    data=content, headers={"Idempotency-Key": uuid.uuid4().hex, "X-File-Name": quote(name), "Content-Type": mime})
                assert response.status == 202, await response.text()
                accepted = (await response.json())["data"]

                async def finished():
                    result = await context.request.get(base + f'/api/v1/jobs/{accepted["job_id"]}')
                    job = (await result.json())["data"]
                    assert job["status"] != "failed", job
                    return job["status"] == "completed"

                await wait_for(finished)
                documents.append(await check_document(context, base, accepted["target_id"], content, sample))
            assert ModelHandler.calls["embeddings"] == 0
            assert not errors, errors
            print("PASS: four formats, PDF coverage and browser workflow; crash recovery HTTP calls", recovery, flush=True)
            (REPORT / "run.json").write_text(json.dumps({"documents": documents, "chaos": recovery,
                "embedding_requests": 0, "browser_errors": errors}, ensure_ascii=False, indent=2), encoding="utf8")
            await browser.close()
    finally:
        (OUT / "browser_errors.json").write_text(json.dumps(errors, ensure_ascii=False), encoding="utf8")
        if active_worker:
            stop(active_worker)
        stop(web)
        model.shutdown()


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--worker-child", action="store_true")
    cli.add_argument("--pause", action="store_true")
    args = cli.parse_args()
    if args.worker_child:
        worker_child(args.pause)
    else:
        asyncio.run(main())
