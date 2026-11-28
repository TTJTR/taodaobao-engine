"""Run source and knowledge UI checks against the local API and isolated PostgreSQL."""

import asyncio
import json
import os
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

from playwright.async_api import async_playwright, expect

from app.core.config import settings
from app.db.database import get_session_factory
from app.db.models import SourcePurpose
from app.services.source_service import SOURCE_JOB_TIMEOUT_SECONDS, SourceService

BASE = "http://127.0.0.1:18756"
OUT = Path("artifacts/e2e_screenshots/knowledge_sources")
UUID_TEXT = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b")


async def nav(page, view):
    await page.locator(f'nav [data-view="{view}"]').click()


async def visit_source(page, title):
    row = page.locator(".data-table tbody tr").filter(has_text=title)
    await expect(row).to_be_visible()
    await row.get_by_role("button", name="查看", exact=True).click()
    await expect(page.locator(".drawer-head h2")).to_have_text(title)


async def import_text(page, title, kind, body):
    await nav(page, "documents")
    await page.get_by_role("button", name="新建导入", exact=False).click()
    await expect(page.get_by_role("button", name="选择飞书资料")).to_be_disabled()
    await expect(page.get_by_role("button", name="粘贴链接")).to_be_disabled()
    await expect(page.locator("#import-panel input[type=file]")).to_have_count(0)
    await page.get_by_role("button", name="粘贴文本").click()
    await page.locator("#import-title").fill(title)
    await page.locator("#text-type").select_option(kind)
    await page.locator("#import-text").fill(body)
    async with page.expect_response(lambda r: r.url.endswith("/sources/import-text")) as sent:
        await page.locator('[data-action="confirm-import"]').click()
    response = await sent.value
    assert response.status == 202, await response.text()
    accepted = (await response.json())["data"]
    source = page.locator(".data-table tbody tr").filter(has_text=title)
    await expect(source).to_contain_text("待校验", timeout=90000)
    await page.locator("#doc-search").fill(title)
    await expect(source).to_be_visible()
    await page.locator("#doc-search").clear()
    await page.locator("#doc-filter").select_option("待校验")
    await visit_source(page, title)
    await page.locator(".drawer-body").get_by_text("展开原文", exact=True).click()
    await expect(page.locator(".drawer-body pre")).to_contain_text(body)
    await page.screenshot(path=OUT / ("source_" + accepted["target_id"][:8] + ".png"))
    await page.get_by_role("button", name="审核提取结果").click()
    return accepted["target_id"]


async def asset_ids(context, collection, source_id):
    response = await context.request.get(f"{BASE}/api/v1/{collection}?page_size=100")
    assert response.ok
    rows = (await response.json())["data"]["items"]
    selected = [row["id"] for row in rows if row["source_id"] == source_id]
    assert selected
    return selected


async def audit_drawer(page, kind, asset_id, source_title, approve):
    suffix = "exp" if kind == "experience" else "cap"
    await page.locator(f"#{suffix}-filter").select_option("待校验")
    opener = page.locator(f'[data-action="open-{kind}"][data-id="{asset_id}"]')
    card = opener.locator("..").locator("..")
    await expect(card).to_contain_text(source_title)
    assert not UUID_TEXT.search(await card.inner_text())
    await opener.click()
    await expect(page.locator(".drawer-head")).to_contain_text(source_title)
    if not approve:
        await page.locator(f'[data-action="reject-{kind}"]').click()
        await expect(page.locator("#toast")).to_contain_text("请填写")
        await page.locator(f"#{suffix}-review-note").fill("隔离验收：这条草稿打回")
        await page.locator(f'[data-action="reject-{kind}"]').click()
        await page.locator(f"#{suffix}-filter").select_option("已打回")
        await expect(opener).to_be_visible()
        return

    name = "审核后保留的" + ("经验" if kind == "experience" else "能力")
    await page.locator(f"#{suffix}-name").fill(name)
    if kind == "capability":
        await page.locator("#cap-input").fill("带环境标识的状态记录")
        await page.locator("#cap-output").fill("结构化状态汇总")
        await page.locator("#cap-limits").fill("只支持查询，不下发控制指令")
    else:
        await page.locator("#exp-risks").fill("依赖上游状态完整性")
    async with page.expect_response(lambda r: r.url.endswith(f"/{asset_id}/review")) as sent:
        await page.locator(f'[data-action="approve-{kind}"]').click()
    result = await sent.value
    assert result.ok, await result.text()
    await page.locator(f"#{suffix}-filter").select_option("已校验")
    await expect(card).to_contain_text(name)
    await expect(card).to_contain_text("已校验")
    await opener.click()
    await page.screenshot(path=OUT / f"{kind}_approved.png")
    await page.locator(f"#{suffix}-review-note").fill("隔离验收：撤回这条资产")
    await page.get_by_role("button", name="停用", exact=True).click()
    await page.locator(f"#{suffix}-filter").select_option("已打回")
    await expect(card).to_contain_text("已打回")
    await expect(card.get_by_text("用于方案")).to_have_count(0)


async def audit_failed_source(page, user_id, title):
    async with get_session_factory()() as session:
        item = await SourceService(session, settings.local_workspace_id, user_id).import_text(
            title=title, content=" ", purpose=SourcePurpose.EXPERIENCE, customer_profile_id=None,
        )
        item.job.updated_at = datetime.now(UTC) - timedelta(seconds=SOURCE_JOB_TIMEOUT_SECONDS + 60)
        await session.commit()
    await nav(page, "documents")
    await page.locator('[data-action="refresh-knowledge"]').click()
    await page.locator("#doc-filter").select_option("处理失败")
    await visit_source(page, title)
    await expect(page.locator(".error-box")).to_contain_text("超时或中断")
    await page.screenshot(path=OUT / "source_failure_retry.png")
    async with page.expect_response(lambda r: r.url.endswith("/retry")) as sent:
        await page.get_by_role("button", name="重新处理").click()
    retried = await sent.value
    assert retried.status == 202, await retried.text()
    retry_job = (await retried.json())["data"]["job_id"]
    assert retry_job != str(item.job.id)
    await expect(page.locator(".data-table tbody tr").filter(has_text=title)).to_contain_text("处理失败")
    await visit_source(page, title)
    await expect(page.locator(".error-box")).to_contain_text("source content is empty")
    await page.locator(".drawer-foot").get_by_role("button", name="关闭").click()


async def audit_real_passages(page):
    result = json.loads(Path("artifacts/knowledge_sources/real_experience.json").read_text(encoding="utf8"))
    assert result["embedding_ready"]
    await nav(page, "experiences")
    await page.locator("#exp-filter").select_option("已校验")
    await page.locator(f'[data-action="open-experience"][data-id="{result["asset_id"]}"]').click()
    await page.get_by_text("核对逐字原文摘录", exact=False).click()
    await expect(page.locator(".drawer-body blockquote").filter(has_text="默认 1000，建议范围 500-2000")).to_be_visible()
    await expect(page.locator(".drawer-body blockquote").filter(has_text="无法保证备用集群的事务完整性").first).to_be_visible()
    passage = page.locator(".drawer-body blockquote").filter(has_text="默认 1000，建议范围 500-2000")
    await passage.scroll_into_view_if_needed()
    await page.screenshot(path=OUT / "real_long_experience.png")


async def main():
    locator = urlparse(settings.database_url or "")
    assert locator.hostname in {"127.0.0.1", "localhost"} and locator.path.startswith("/knowledge_eval_")
    OUT.mkdir(parents=True, exist_ok=True)
    prefix = "验收 " + uuid.uuid4().hex[:6]
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chrome")
        context = await browser.new_context(viewport={"width": 1480, "height": 1000})
        auth = await context.request.post(BASE + "/api/v1/auth/local/login",
            headers={"Idempotency-Key": uuid.uuid4().hex},
            data={"username": os.environ["APP_LOCAL_ADMIN_USERNAME"], "password": os.environ["APP_LOCAL_ADMIN_PASSWORD"]})
        assert auth.ok, await auth.text()
        me = await context.request.get(BASE + "/api/v1/me")
        user_id = uuid.UUID((await me.json())["data"]["id"])
        page = await context.new_page()
        errors = []
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("response", lambda r: errors.append(f"{r.status} {r.url}") if r.status >= 400 else None)
        try:
            await page.goto(BASE + "/index.html")
            exp_title = prefix + " 历史方案"
            exp = await import_text(page, exp_title, "历史方案", "隔离模拟项目复盘：上游状态缺字段时，告警被推迟；团队补齐状态检查，验收时可稳定回放故障。")
            await audit_drawer(page, "experience", (await asset_ids(context, "experiences", exp))[0], exp_title, True)
            cap_title = prefix + " PRD"
            cap = await import_text(page, cap_title, "PRD能力说明", "运行状态汇总功能：输入为带环境标识的状态记录；输出为结构化状态汇总。限制：只支持查询，不下发控制指令。")
            cap_items = await asset_ids(context, "capabilities", cap)
            await audit_drawer(page, "capability", cap_items[0], cap_title, True)
            if len(cap_items) < 2:
                second = await import_text(page, cap_title + " 打回样例", "PRD能力说明", "标签过滤功能接受标签参数并返回匹配条目，不修改资料。")
                await audit_drawer(page, "capability", (await asset_ids(context, "capabilities", second))[0], cap_title + " 打回样例", False)
            else:
                await audit_drawer(page, "capability", cap_items[1], cap_title, False)
            await audit_failed_source(page, user_id, prefix + " 超时资料")
            await audit_real_passages(page)
            assert not errors, errors
            print("PASS: source import, filters, details, approval, rejection/disable, stale failure/retry, real excerpts; no HTTP or JS errors")
        finally:
            (OUT / "browser_errors.json").write_text(json.dumps(errors, ensure_ascii=False, indent=2), encoding="utf8")
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
