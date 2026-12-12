"""Publish a checked single-part work order using the real workspace UI."""

import json
import os
from zipfile import ZipFile
from pathlib import Path
from uuid import uuid4

import httpx
from playwright.sync_api import expect, sync_playwright
from cloud_document_acceptance import call


def main():
    root = Path(os.environ["CAD_PILOT_DIR"])
    work = json.loads((root / "http-evidence.json").read_text())
    owner = json.loads(Path(os.environ["CAD_NATIVE_E2E_PRIVATE"]).read_text())["owner"]
    web = os.environ["CAD_NATIVE_E2E_WEB"]
    errors = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            args=[
                "--use-gl=angle",
                "--use-angle=swiftshader",
                "--enable-unsafe-swiftshader",
            ],
        )
        page = browser.new_page(viewport={"width": 1440, "height": 1050})
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(web)
        page.locator('input[type="text"]').fill(owner["phone"])
        page.locator('input[type="password"]').fill(owner["password"])
        page.locator('button[type="submit"]').click()
        expect(page.get_by_role("button", name="新建设计", exact=True)).to_be_visible(
            timeout=20000
        )
        page.goto(web + "?document=" + work["document_id"])
        panel = page.get_by_test_id("cloud-document-panel")
        expect(panel).to_be_visible(timeout=45000)
        summary = panel.locator("summary", has_text="文档详情")
        if not summary.evaluate("el=>el.parentElement.open"):
            summary.click()
        expect(panel.get_by_text("fixture.FCStd", exact=True)).to_be_visible()
        page.get_by_role("tab", name="版本", exact=True).click()
        release = page.get_by_test_id("document-releases")
        release.locator("summary", has_text="版本发布与 BOM").click()
        release.get_by_role("textbox", name="发布名称").fill("QA " + uuid4().hex[:10])
        expect(release.get_by_label("按单零件工单交付")).to_be_checked()
        expect(release.get_by_label("工单标识")).to_be_disabled()
        expect(release.get_by_label("CAD 和图纸文件名")).to_have_value("Pilot-100")
        for label, value in [
            ("料号值", "QA-PLATE"),
            ("材料值", "6061"),
            ("表面处理值", "as machined"),
            ("工单及属性依据", "Browser fixture specification"),
            ("复核记录", "Checked current revision"),
        ]:
            release.get_by_label(label, exact=True).fill(value)
        with ZipFile(root / "delivery.zip") as archive:
            pdf = archive.read("Pilot-100.pdf")
        release.get_by_label("已复核 PDF").set_input_files(
            {"name": "fixture.pdf", "mimeType": "application/pdf", "buffer": pdf}
        )
        release.get_by_label("图纸来源").fill("Internal dimensioned fixture sheet")
        release.get_by_label("尺寸复核依据及结果").fill(
            "Verified 100 x 30 x 5, hole pitch 80 mm"
        )
        submit = release.get_by_role("button", name="创建不可变发布")
        assert not release.locator("form").evaluate("el=>el.checkValidity()")
        release.get_by_label("已对照修订", exact=False).check()
        assert release.locator("form").evaluate("el=>el.checkValidity()")
        with page.expect_response(
            lambda r: r.url.endswith("/releases") and r.request.method == "POST"
        ) as submission:
            submit.click()
        assert submission.value.status == 202, submission.value.text()
        ident = submission.value.json()["release_id"]
        result = release.get_by_test_id("release-result")
        expect(result).to_have_attribute("data-release", ident, timeout=120000)
        expect(result).to_contain_text("工单 Internal independent plate inspection")
        expect(result).to_contain_text("下游接收待确认")
        expect(result.get_by_role("table", name="发布 BOM")).to_be_visible()
        with page.expect_download() as download:
            result.get_by_role("button", name="下载完整发布包").click()
        download.value.save_as(root / "browser-release.zip")
        client = httpx.Client(headers={"Authorization": "Bearer " + owner["token"]})
        path = "/api/documents/" + work["document_id"]
        before = call(client, "GET", path)
        plate = next(f for f in before["features"] if f["kernel_name"] == "Plate")
        target = (
            next(p["value"] for p in plate["parameters"] if p["id"] == "Plate.Length")
            + 2
        )
        page.goto(web + "?document=" + work["document_id"])
        tree = page.get_by_test_id("cloud-document-panel")
        tree.get_by_role("treeitem", name=plate["label"], exact=True).click()
        tree.get_by_role("spinbutton", name="Plate.Length", exact=True).fill(
            str(target)
        )
        tree.locator("summary", has_text="改型验收项").click()
        select = tree.get_by_role("combobox", name="检查量")
        select.select_option("Plate.Height")
        tree.get_by_role("button", name="保持原值").click()
        select.select_option("Result.XLength")
        tree.get_by_role("button", name="指定联动值").click()
        tree.get_by_label("Result.XLength 预期联动值").fill(str(target))
        tree.get_by_label("指定本次改型的交付清单").check()
        tree.get_by_label("CAD 和图纸文件名").fill("Pilot-next-" + str(int(target)))
        with page.expect_response(
            lambda r: r.url.endswith("/operations") and r.request.method == "POST"
        ) as submitted:
            tree.get_by_role("button", name="提交参数变更", exact=True).click()
        assert submitted.value.status == 202, submitted.value.text()
        edit_id = submitted.value.json()["workflow_run_id"]
        task = page.get_by_role("region", name="文档任务")
        task.get_by_role("button", name="确认并继续").click(timeout=90000)
        task.get_by_role("button", name="审阅任务变更").click(timeout=150000)
        dialog = page.get_by_role("dialog", name="变更审查")
        table = dialog.get_by_role("table", name="改型逐项验收")
        expect(table).to_contain_text("Plate.Height")
        expect(table).to_contain_text("Result.XLength")
        expect(table.get_by_text("通过", exact=True)).to_have_count(3)
        dialog.get_by_role("textbox", name="审查意见", exact=True).fill(
            "Checked all three quantities and reviewed the advisory report"
        )
        dialog.get_by_role("button", name="应用修改", exact=True).click()
        expect(dialog.get_by_text("审查状态：committed", exact=True)).to_be_visible(
            timeout=30000
        )
        after = call(client, "GET", path)
        assert after["head_revision_id"] != before["head_revision_id"] and after[
            "work_order"
        ]["filename_stem"] == "Pilot-next-" + str(int(target))
        assert (
            call(client, "GET", path + "/releases/" + ident)["source_revision_id"]
            == before["head_revision_id"]
        )
        page.goto(web + "?document=" + work["document_id"])
        page.get_by_role("tab", name="版本", exact=True).click()
        release = page.get_by_test_id("document-releases")
        release.locator("summary", has_text="版本发布与 BOM").click()
        expect(release.get_by_label("已复核 PDF")).to_have_value("")
        expect(release.get_by_label("已对照修订", exact=False)).not_to_be_checked()
        assert not errors, errors
        print(
            "PILOT_BROWSER="
            + json.dumps(
                {
                    "document_id": work["document_id"],
                    "release_id": ident,
                    "unchecked_form_blocked": True,
                    "checked_release_downloaded": True,
                    "ui_edit_workflow": edit_id,
                    "ui_revision_id": after["head_revision_id"],
                    "reviewed_checks": 3,
                    "new_revision_requires_fresh_drawing_review": True,
                    "page_errors": errors,
                }
            ),
            flush=True,
        )
        browser.close()


if __name__ == "__main__":
    main()
