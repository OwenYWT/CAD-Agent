"""Real chat, FreeCAD, candidate review and edit. Only provider replies are controlled."""
import asyncio
import json
import os
from pathlib import Path
from uuid import UUID

from playwright.async_api import async_playwright, expect
from sqlalchemy import text

from app.agent.durable_planner import DurableAgentPlanner
from app.db import close_database, tenant_transaction
from app.domain.identity import user_principal
from app.execution.composition import get_execution_backend
from app.temporal_client import get_temporal_client
from app.workers.workflow_worker import build_agent_v2_workflow_worker, build_workflow_worker
from tests.integration.test_temporal_mcadd_workflow import _NativeAPIProgramFixture
from tests.test_versioned_design import provider, proposals


async def main():
    accounts = json.loads(Path(os.environ['CAD_NATIVE_E2E_PRIVATE']).read_text())
    account = accounts['owner']
    out = Path(os.environ['CAD_BROWSER_REPORT_ROOT']) / 'browser-chat-acceptance'
    out.mkdir(parents=True, exist_ok=False)
    owner = user_principal(account['user']['id'])
    client = await get_temporal_client()
    objective = '制作一块宽40毫米的板'
    question = ('ask_design_question', {'question': '需要改为多宽？'})
    planner = provider(proposals(40, text=objective)[1], question, question, question)
    backend = get_execution_backend()
    errors = []
    async with build_workflow_worker(client, backend=backend), build_agent_v2_workflow_worker(
            client, backend=backend, durable_planner=DurableAgentPlanner(planner=planner),
            freecad_operations=_NativeAPIProgramFixture()), async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True, args=['--enable-unsafe-swiftshader'])
        page = await browser.new_page(viewport={'width': 1440, 'height': 1000})
        page.on('pageerror', lambda error: errors.append(str(error)))
        try:
            await page.goto(os.environ['CAD_NATIVE_E2E_WEB'])
            await page.locator('#account').fill(account['phone'])
            await page.locator('#password').fill(account['password'])
            await page.locator('button[type=submit]').click()
            await page.get_by_role('button', name='新建设计', exact=True).click()
            switch = page.get_by_role('switch', name='验收', exact=True)
            await expect(switch).not_to_be_checked()
            await page.get_by_role('textbox', name='工程需求', exact=True).fill(objective)
            await page.set_viewport_size({'width': 375, 'height': 812})
            await expect(switch).to_be_in_viewport(ratio=1)
            send = page.get_by_role('button', name='开始创建', exact=True)
            await expect(send).to_be_in_viewport(ratio=1)
            switch_box, send_box = await switch.bounding_box(), await send.bounding_box()
            centers = [box['y'] + box['height'] / 2 for box in (switch_box, send_box)]
            assert abs(centers[0] - centers[1]) < 1, (switch_box, send_box)
            await switch.click()
            await expect(switch).to_be_checked()
            await switch.click()
            await expect(switch).not_to_be_checked()
            await page.locator('.ww-chat-composer').screenshot(path=str(out / 'composer.png'))
            await page.set_viewport_size({'width': 1440, 'height': 1000})
            await page.screenshot(path=str(out / 'start.png'))
            await page.get_by_role('button', name='开始创建', exact=True).click()
            card = page.locator('[data-testid=authoritative-task]:visible')
            await expect(card).to_have_attribute('data-task-phase', 'candidate', timeout=180000)
            run = UUID(await card.get_attribute('data-task-id'))
            await expect(card).to_contain_text('未验收')
            async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
                snapshot = await conn.scalar(text('SELECT request_payload FROM workflow_runs WHERE id=:id'), {'id': run})
                assert snapshot['operation_context']['acceptance_enabled'] is False
                initial_revision = snapshot['expected_base_revision_id']
                geometry, = (await conn.execute(text(
                    'SELECT gate,evidence FROM agent_validation_evidence WHERE workflow_run_id=:id'),
                    {'id': run})).all()
                assert geometry.gate == 'geometry' and geometry.evidence['request_sha256']
            assert len(planner._client.requests) == 1
            await page.screenshot(path=str(out / 'candidate.png'))
            await card.get_by_role('button', name='审阅候选与参数变化', exact=True).click()
            dialog = page.get_by_role('dialog', name='变更审查', exact=True)
            await expect(dialog).to_contain_text('未验收')
            await dialog.get_by_role('button', name='应用修改', exact=True).click()
            await expect(dialog.get_by_text('审查状态：committed', exact=True)).to_be_visible(timeout=30000)
            await dialog.get_by_role('button', name='关闭', exact=True).last.click()
            await expect(switch).not_to_be_checked()
            await switch.press('Space')
            await expect(switch).to_be_checked()
            await page.get_by_role('textbox', name='询问 Agent', exact=True).fill('把板加宽一些')
            await page.get_by_role('button', name='发送需求', exact=True).click()
            await expect(card).to_have_attribute('data-task-phase', 'needs_input', timeout=90000)
            edit = UUID(await card.get_attribute('data-task-id'))
            assert edit != run
            async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
                snapshot = await conn.scalar(text('SELECT request_payload FROM workflow_runs WHERE id=:id'), {'id': edit})
                assert snapshot['operation'] == 'modify'
                assert snapshot['operation_context'].get('acceptance_enabled', True) is True
            assert 'submit_inspection' in [tool['function']['name'] for tool in planner._client.requests[1]['tools']]
            await expect(switch).to_have_count(0)
            api = os.environ['CAD_NATIVE_E2E_URL'] + '/api/tasks'
            headers = {'Authorization': 'Bearer ' + account['token']}

            async def cancel(task):
                response = await page.request.post(f"{api}/{task}/cancel", headers=headers,
                                                   data={'reason': 'End clarification test'})
                assert response.ok, response.status
                await expect(card).to_have_attribute('data-task-phase', 'cancelled', timeout=30000)
                await expect(switch).not_to_be_checked()

            await cancel(edit)
            # An editable project may be displaying a read-only historical
            # revision. The original failed task remains independently retryable.
            await switch.click()
            await page.locator('button[aria-controls=workspace-actions]').click()
            await page.locator('#workspace-actions').get_by_role('button', name='版本', exact=True).click()
            history_row = page.locator(f'[data-revision-id="{initial_revision}"]')
            await history_row.get_by_role('button', name='查看此版本', exact=True).click()
            committed = page.get_by_role('button', name='查看已提交版本', exact=True)
            await expect(committed).to_be_visible(timeout=30000)
            await page.get_by_role('button', name='返回 Agent', exact=True).click()
            await expect(card.get_by_role('button', name='重试本次任务', exact=True)).to_be_enabled()
            await expect(page.get_by_role('textbox', name='询问 Agent', exact=True)).to_be_disabled()
            await expect(switch).to_be_checked()
            await expect(switch).to_be_enabled()
            await switch.click()
            await page.locator('button[aria-controls=workspace-actions]').click()
            await page.locator('#workspace-actions').get_by_role('button', name='版本', exact=True).click()
            await committed.click()
            await page.get_by_role('button', name='返回 Agent', exact=True).click()
            await expect(switch).not_to_be_checked()
            parent = edit
            retries = []
            for enabled in (False, True):
                if enabled:
                    await switch.click()
                    await page.get_by_role('textbox', name='询问 Agent', exact=True).fill('另一个尚未发送的需求')
                    await page.get_by_role('button', name='发送需求', exact=True).click()
                    button = page.get_by_role('button', name='重试原任务', exact=True)
                else:
                    button = card.get_by_role('button', name='重试本次任务', exact=True)
                path = f'/api/tasks/{parent}/retry'
                if enabled:
                    lost = []

                    async def lose_receipt(route):
                        response = await route.fetch()
                        assert response.status == 202
                        lost.append((route.request.post_data_json, (await response.json())['workflow_run_id']))
                        await route.abort()

                    await page.route('**' + path, lose_receipt, times=1)
                    await button.click()
                    await expect(page.get_by_text('暂未收到重试回执', exact=False)).to_be_visible(timeout=30000)
                    await switch.click()
                    await button.click()
                    await expect(page.get_by_text('上一次重试已开启验收', exact=False)).to_be_visible()
                    # The choice defaults to off after reloading the session,
                    # while an unconfirmed request still needs its original key.
                    await page.reload()
                    await expect(card).to_have_attribute('data-task-id', str(parent), timeout=30000)
                    await expect(switch).not_to_be_checked()
                    button = card.get_by_role('button', name='重试本次任务', exact=True)
                    await button.click()
                    await expect(page.get_by_text('上一次重试已开启验收', exact=False)).to_be_visible()
                    await switch.click()
                async with page.expect_response(lambda r: r.url.endswith(path) and r.request.method == 'POST') as hit:
                    await button.click()
                receipt = await hit.value
                assert receipt.status == 202, await receipt.text()
                body = receipt.request.post_data_json
                assert body.get('acceptance_enabled') is enabled, body
                child = (await receipt.json())['workflow_run_id']
                if enabled:
                    assert lost == [(body, child)]
                await expect(card).to_have_attribute('data-task-id', child)
                await expect(card).to_have_attribute('data-task-phase', 'needs_input', timeout=90000)
                async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
                    retried = await conn.scalar(text('SELECT request_payload FROM workflow_runs WHERE id=:id'),
                                                {'id': UUID(child)})
                assert retried['objective'] == snapshot['objective']
                assert retried['expected_base_revision_id'] == snapshot['expected_base_revision_id']
                assert retried['operation_context'].get('acceptance_enabled', True) is enabled
                tools = {tool['function']['name'] for tool in planner._client.requests[-1]['tools']}
                assert ('submit_inspection' in tools) is enabled and ('submit_design' in tools) is not enabled
                duplicate = await page.request.post(f'{api}/{parent}/retry', headers=headers, data=body)
                assert duplicate.ok and (await duplicate.json())['workflow_run_id'] == child
                conflict = await page.request.post(f'{api}/{parent}/retry', headers=headers,
                                                   data={**body, 'acceptance_enabled': not enabled})
                assert conflict.status == 409, await conflict.text()
                invalid = await page.request.post(f'{api}/{parent}/retry', headers=headers,
                                                  data={**body, 'acceptance_enabled': str(enabled)})
                assert invalid.status == 422, await invalid.text()
                denied = await page.request.post(f'{api}/{parent}/retry', data=body,
                                                 headers={'Authorization': 'Bearer ' + accounts['editor']['token']})
                assert denied.status in (403, 404), denied.status
                retries.append({'child':child, 'enabled':enabled})
                parent = UUID(child)
                await cancel(parent)
            assert len(planner._client.requests) == 4
            assert not errors, errors
            (out / 'report.json').write_text(json.dumps({'design_only': str(run), 'inspected_edit': str(edit),
                                                         'retries': retries}))
        except BaseException:
            await page.screenshot(path=str(out / 'failure.png'))
            raise
        finally:
            await browser.close()
    await close_database()


if __name__ == '__main__':
    asyncio.run(main())
