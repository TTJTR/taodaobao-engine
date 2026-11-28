"""Exercise the tender UI against local FastAPI, PostgreSQL and the real Worker."""

import asyncio
import csv
import json
import os
import re
import uuid
from pathlib import Path
from urllib.parse import urlparse

from playwright.async_api import async_playwright, expect
from sqlalchemy import select

from app.core.config import settings
from app.db.database import get_session_factory
from app.db.models import Capability, ReviewStatus, Source, SourceFreshness, SourcePurpose, SourceStatus, SourceType, User
from app.services.tender_service import TenderService
from tests.test_tender_parse_worker import mixed_pdf_bytes

BASE = os.environ.get("TENDER_BROWSER_URL", "http://127.0.0.1:18755").rstrip("/")
OUT = Path("artifacts/e2e_screenshots/tender_interactions")
TITLE = "TiDB 监控框架概述"
GAP = "TiDB 监控性能指标必须提供"
SLA = "生产环境系统可用率达到 99.99%"


async def seed(user_id: uuid.UUID, suffix: str) -> str:
    workspace = settings.local_workspace_id
    async with get_session_factory()() as db:
        user = await db.scalar(select(User).where(User.id == user_id, User.workspace_id == workspace))
        assert user is not None
        service = TenderService(db, workspace, user_id)
        original = Path("eval_fixtures/real_public/knowledge/tidb-monitoring-framework.md").read_text(encoding="utf8")
        for title, text, name in [
            (TITLE, original, "TiDB 监控性能指标"),
            ("隔离测试 SLA 证据", SLA + "。生产环境并发达到 200 人。", "生产环境系统可用率及并发"),
        ]:
            source = Source(
                workspace_id=workspace, imported_by_id=user_id, type=SourceType.PASTED_TEXT,
                purpose=SourcePurpose.CAPABILITY, title=title, content=text,
                status=SourceStatus.COMPLETED, freshness_status=SourceFreshness.CURRENT, content_version=1,
            )
            db.add(source)
            await db.flush()
            db.add(Capability(
                workspace_id=workspace, source_id=source.id, data={"name": name, "description": name},
                review_status=ReviewStatus.VERIFIED, embedding_ready=True, source_version_at_review=1,
                embedding=[1.0] + [0.0] * 1023,
            ))
        await db.commit()
        tender = await service.create_tender(
            title=f"浏览器验收 {suffix}", customer_profile_id=None,
            pasted_text="\n".join([
                GAP, "生产环境系统可用率至少 95%", "生产环境并发至少 100 人",
                "必须提供飞行跑道进近灯光", "必须按时签署附属合同",
            ]),
            content_base64=None, filename=None, mime_type=None,
        )
        requirements = await service.list_requirements(tender.id)
        for row, category in zip(requirements, ["technical", "technical", "technical", "compliance", "general"], strict=True):
            row.category = category
        await db.commit()
        matrix = await service.create_matrix(tender.id, [], [], None)
        _, rows = await service.list_matrix_items(matrix.id)
        assert sum(row.verification["state"] == "supported" for row, _ in rows) >= 2
        gap = next(row for row, req in rows if GAP in req.requirement_text)
        assert gap.verification["state"] == "insufficient" and gap.verification["evidence"]
        assert all(not re.match(r"^(title|summary|aliases):", entry["quote"]) for entry in gap.verification["evidence"])
        return str(tender.id)


async def select_tender(root, tender_id):
    await root.locator(f'#tender option[value="{tender_id}"]').wait_for(state="attached")
    await root.locator("#tender").select_option(tender_id)
    await expect(root.locator("#outline [data-category=technical]")).to_be_visible()


async def review(page, root, row, action, expected, answer=None):
    await row.click()
    if answer is not None:
        await root.locator("#answer").fill(answer)
    async with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/review")) as sent:
        await root.locator(f'[data-review="{action}"]').click()
    response = await sent.value
    assert response.ok, await response.text()
    await expect(row).to_contain_text(expected)
    await expect(root.locator("#tender-feedback")).to_contain_text("审核已保存")
    if answer is not None:
        await expect(root.locator("#answer")).to_have_value(answer)


async def check_matrix(page, root, tender_id, tag):
    await select_tender(root, tender_id)
    cards = root.locator("#items [data-item]")
    total = await cards.count()
    assert total == 5, total
    for name in ("general", "compliance", "technical"):
        category = root.locator(f'#outline [data-category="{name}"]')
        count = int(re.search(r"(\d+) 条要求", await category.inner_text()).group(1))
        await category.click()
        await expect(category).to_have_attribute("aria-pressed", "true")
        await expect(cards).to_have_count(count)
        await expect(root.locator(f'#items [data-item-category="{name}"]')).to_have_count(count)
        if name == "technical":
            await page.screenshot(path=OUT / f"{tag}_technical.png")
        await category.click()
        await expect(root.locator('#outline [data-category=""]')).to_have_attribute("aria-pressed", "true")
        await expect(cards).to_have_count(total)

    await root.locator("#batch").click()
    await expect(root.locator("#tender-feedback")).to_contain_text("请先勾选响应项")
    await root.locator("#select-all").check()
    await expect(root.locator("#items [data-select]:checked")).to_have_count(total)
    await root.locator("#select-all").uncheck()
    await expect(root.locator("#items [data-select]:checked")).to_have_count(0)

    gaps = root.locator('#items [data-gap="true"]')
    gap_count = await gaps.count()
    assert gap_count == 3, gap_count
    await expect(root.locator("#summary")).to_contain_text(f"{gap_count} 个证据缺口")
    await root.locator("#filter").select_option("risk")
    await expect(cards).to_have_count(gap_count)
    await root.locator("#filter").select_option("mandatory")
    await expect(cards).to_have_count(3)
    await root.locator("#filter").select_option("all")

    row = cards.filter(has_text=GAP)
    await row.locator("[data-select]").check()
    async with page.expect_response(lambda r: r.request.method == "POST" and "/batch-review" in r.url) as sent:
        await root.locator("#batch").click()
    response = await sent.value
    assert response.ok and len(response.request.post_data_json["item_ids"]) == 1, await response.text()
    await expect(row).to_contain_text("待补证据")
    await expect(root.locator("#tender-feedback")).to_contain_text("已标记 1 项")
    await expect(root.locator("#items [data-select]:checked")).to_have_count(0)

    await row.click()
    await expect(root.locator(".internal-evidence")).to_contain_text(TITLE)
    await expect(root.locator(".internal-evidence")).to_contain_text("来源 v1")
    await expect(root.locator("#detail table")).to_contain_text(TITLE)
    await expect(root.locator("#detail table")).not_to_contain_text(re.compile(r"\b(title|summary|aliases):"))
    await root.locator('[data-review="approve"]').click()
    await expect(root.locator("#review-feedback")).to_contain_text("不能通过")
    await root.locator('[data-review="edit_and_approve"]').click()
    await expect(root.locator("#review-feedback")).to_contain_text("请补充有效证据")
    await page.screenshot(path=OUT / f"{tag}_insufficient.png")

    await review(page, root, row, "reject", "已拒绝")
    await review(page, root, row, "needs_evidence", "待补证据")
    await review(page, root, cards.filter(has_text="可用率至少"), "approve", "已通过")
    await review(page, root, cards.filter(has_text="并发至少"), "edit_and_approve", "已通过", "可按核验原文响应")

    async with page.expect_download() as pending:
        await root.locator("#export").click()
    downloaded = await pending.value
    with (await downloaded.path()).open(encoding="utf-8-sig", newline="") as result:
        rows = list(csv.reader(result))
    assert downloaded.suggested_filename.endswith(".csv")
    assert len(rows) == total + 1 and any(GAP in field for row in rows for field in row)
    await expect(root.locator("#tender-feedback")).to_contain_text("已下载响应矩阵 CSV")
    await page.screenshot(path=OUT / f"{tag}_reviewed.png")
    print(f"{tag}: {total} rows, {gap_count} evidence gaps, category counts, 4 review actions, batch and CSV passed")


async def check_upload(page, root, label):
    await page.get_by_role("button", name="上传招标文件").click()
    await expect(page.get_by_role("heading", name="上传招标文件或 RFP")).to_be_visible()
    await page.get_by_role("button", name="取消", exact=True).click()
    await page.get_by_role("button", name="上传招标文件").click()
    await page.locator("#v2-t-title").fill(label)
    await page.locator("#v2-t-file").set_input_files({
        "name": "mixed-scan.pdf", "mimeType": "application/pdf", "buffer": mixed_pdf_bytes(),
    })
    await expect(page.locator("#v2-t-file-summary")).to_contain_text("mixed-scan.pdf")
    await page.get_by_role("button", name="导入、拆解并生成响应矩阵").click()
    await expect(root.locator("#title")).to_have_text(label, timeout=20000)
    await expect(root.locator("#parse-coverage-text")).to_contain_text("第 2 页未提取到文本")
    await expect(root.locator("#generate")).to_be_hidden()
    await page.screenshot(path=OUT / "embedded_scan_warning.png")
    await root.locator("#ack-coverage").click()
    await expect(root.locator("#generate")).to_be_visible()
    await root.locator("#generate").click()
    await expect(root.locator("#items [data-item]").first).to_be_visible(timeout=15000)
    print("embedded: upload, unreadable page warning, acknowledgement and matrix generation passed")


async def main():
    assert urlparse(BASE).hostname in {"127.0.0.1", "localhost"}
    assert urlparse(settings.database_url or "").hostname in {"127.0.0.1", "localhost"}
    assert urlparse(settings.database_url or "").path.startswith("/tender_ui_"), "Use the isolated tender UI database"
    OUT.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chrome")
        context = await browser.new_context(viewport={"width": 1480, "height": 1000}, accept_downloads=True)
        # Establish a real session before opening the pages so an expected logged-out 401
        # does not obscure browser errors from the tender interactions.
        login = await context.request.post(f"{BASE}/api/v1/auth/local/login", headers={"Idempotency-Key": uuid.uuid4().hex}, data={
            "username": os.environ["APP_LOCAL_ADMIN_USERNAME"], "password": os.environ["APP_LOCAL_ADMIN_PASSWORD"],
        })
        assert login.ok, await login.text()
        me = await context.request.get(f"{BASE}/api/v1/me")
        identity = (await me.json())["data"]
        user_id = uuid.UUID(identity.get("id") or identity["user"]["id"])
        ids = {tag: await seed(user_id, tag + " " + uuid.uuid4().hex[:6]) for tag in ("embedded", "standalone")}
        page = await context.new_page()
        errors = []
        page.on("console", lambda m: errors.append(("console", m.text)) if m.type == "error" else None)
        page.on("pageerror", lambda e: errors.append(("page", str(e))))
        page.on("response", lambda r: errors.append(("http", r.status, r.url)) if r.status >= 400 else None)
        try:
            await page.goto(f"{BASE}/index.html")
            await page.locator('nav [data-view="intelligence"]').click()
            await page.get_by_role("tab", name="招标响应").click()
            frame = page.frame_locator("iframe.integrated-frame")
            await check_matrix(page, frame, ids["embedded"], "embedded")
            await check_upload(page, frame, "混合 PDF " + uuid.uuid4().hex[:6])
            await page.goto(f"{BASE}/v2_tender.html")
            await check_matrix(page, page, ids["standalone"], "standalone")
            await page.set_viewport_size({"width": 820, "height": 960})
            await page.locator("#close-review").click()
            await page.locator("#items [data-item]").first.click()
            await expect(page.locator("#detail")).to_be_visible()
            await page.screenshot(path=OUT / "standalone_narrow_review.png")
            await page.locator("#close-review").click()
            await expect(page.locator("#detail")).to_be_hidden()
            assert not errors, errors
            print("browser: no console errors, page errors, or HTTP errors")
        finally:
            (OUT / "browser_errors.json").write_text(json.dumps(errors, ensure_ascii=False, indent=2), encoding="utf8")
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
