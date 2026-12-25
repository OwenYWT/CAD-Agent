"""CI browser contract: real auth, native kernel, candidate and saved revision.

The browser interrupts selected requests before delivery or after the real
response. Provider-driven operations are covered separately by task_state_browser.
"""
import json
import os
from pathlib import Path
from uuid import uuid4
import httpx
from playwright.sync_api import sync_playwright, expect
from native_first_candidate_browser import SEED
from runtime_fixture import run_native_seed

private = json.loads(Path(os.environ['CAD_NATIVE_E2E_PRIVATE']).read_text())
out = Path(os.environ['CAD_BROWSER_CONTRACT_REPORT']); out.mkdir(parents=True, exist_ok=False)


def seed_candidate(label, log_name):
    session, panel = str(uuid4()), str(uuid4())
    title = label + ' ' + session[:8]
    result = run_native_seed(SEED, [private['owner']['user']['id'], session, panel, title])
    (out/log_name).write_text(result.stdout + result.stderr)
    assert result.returncode == 0, f'native fixture failed, see {log_name}'
    data = next(line.split('=', 1)[1] for line in result.stdout.splitlines() if line.startswith('FIRST_CANDIDATE='))
    return title, json.loads(data)


errors = []
with httpx.Client(base_url=os.environ['CAD_NATIVE_E2E_URL'], headers={'Authorization': 'Bearer ' + private['owner']['token']}) as api:
    # The packaged permission and engineering checks need the browser's saved
    # document intact. Exercise remote rollback on a different native document.
    rollback_title, rollback = seed_candidate('Rollback contract', 'rollback-seed.log')
    rollback_path = '/api/change-sets/' + rollback['change_set_id']
    api.post(rollback_path + '/accept', json={'note': '独立回滚验证'}).raise_for_status()
    api.post(rollback_path + '/commit').raise_for_status()
    rollback_revision = api.get('/api/documents/' + rollback['document_id']).raise_for_status().json()['head_revision_id']
    assert rollback_revision != rollback['base_revision_id']
    title, fixture = seed_candidate('Browser contract', 'seed.log')
    assert rollback['document_id'] != fixture['document_id']
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, args=['--use-gl=angle','--use-angle=swiftshader','--enable-unsafe-swiftshader'])
        context = browser.new_context(viewport={'width':1440,'height':1000})
        page = context.new_page()
        page.context.tracing.start(screenshots=True, snapshots=True)
        page.on('pageerror', lambda error: errors.append(str(error)))
        try:
            page.goto(os.environ['CAD_NATIVE_E2E_WEB'])
            page.locator('input[type=text]').fill(private['owner']['phone'])
            page.locator('input[type=password]').fill(private['owner']['password'])
            page.locator('button[type=submit]').click()
            page.get_by_role('button', name=title, exact=False).first.click()
            scene = page.get_by_test_id('document-scene')
            expect(scene).to_have_attribute('data-revision', __import__('re').compile('.+'), timeout=90000)
            page.evaluate('window.__contractCanvas=document.querySelector("[data-testid=document-scene] canvas")')
            # Drafting a review in the composer must not modify the candidate or submit a new task.
            writes = []
            page.on('request', lambda request: writes.append(request.url.split('?')[0])
                    if request.method in ('POST', 'PUT', 'PATCH', 'DELETE') and '/api/' in request.url else None)
            page.get_by_role('textbox', name='询问 Agent', exact=True).fill('保留中心孔，下一步核对厚度。')
            page.get_by_role('button', name='发送需求', exact=True).click()
            dialog = page.get_by_role('dialog', name='变更审查')
            expect(dialog.get_by_role('textbox', name='审查意见')).to_have_value('保留中心孔，下一步核对厚度。')
            assert not writes
            assert api.get('/api/change-sets/' + fixture['change_set_id']).raise_for_status().json()['status'] == 'pending_review'
            assert api.get('/api/documents/' + fixture['document_id']).raise_for_status().json()['head_revision_id'] == fixture['base_revision_id']
            dialog.get_by_role('button', name='关闭', exact=True).last.click()
            page.get_by_role('button', name='审阅候选与参数变化', exact=True).click()
            expect(dialog.get_by_role('textbox', name='审查意见')).to_have_value('')
            expect(dialog.get_by_role('button', name='应用修改', exact=True)).to_be_visible()
            change_path = '/api/change-sets/' + fixture['change_set_id']
            commit_route = '**' + change_path + '/commit'
            page.route(commit_route, lambda route: route.abort('connectionreset'), times=1)
            dialog.get_by_role('button', name='应用修改', exact=True).click()
            expect(dialog.get_by_text('审查状态：accepted', exact=True)).to_be_visible()
            expect(dialog.get_by_role('button', name='继续保存', exact=True)).to_be_enabled()
            dialog.get_by_role('button', name='关闭', exact=True).last.click()
            card = page.get_by_test_id('authoritative-task')
            expect(card).to_contain_text('已接受，等待保存')
            expect(card.locator('.ww-saved-mark')).to_have_count(0)
            assert api.get(change_path).raise_for_status().json()['status'] == 'accepted'
            assert api.get('/api/documents/'+fixture['document_id']).raise_for_status().json()['state_version'] == 0
            assert page.evaluate('window.__contractCanvas===document.querySelector("[data-testid=document-scene] canvas")')
            expect(scene).to_have_attribute("data-revision", api.get(change_path).json()["candidate_revision_id"])
            page.screenshot(path=str(out/'accepted.png'))
            # A second tab must be able to resume after a reload without a second accept.
            reloaded = page.context.new_page()
            reloaded.goto(page.url)
            reloaded.get_by_role('button', name=title, exact=False).first.click()
            expect(reloaded.get_by_test_id('authoritative-task')).to_contain_text('已接受，等待保存', timeout=20000)
            reloaded.reload()
            expect(reloaded.get_by_test_id('authoritative-task')).to_contain_text('已接受，等待保存', timeout=20000)
            reloaded.close()
            card.get_by_role('button', name='继续保存', exact=True).click()
            def lose_reply(route):
                assert route.fetch().ok
                route.abort('connectionreset')
            page.route(commit_route, lose_reply, times=1)
            dialog.get_by_role('button', name='继续保存', exact=True).click()
            expect(dialog.get_by_text('审查状态：committed', exact=True)).to_be_visible(timeout=30000)
            assert sum(url.endswith(change_path+'/accept') for url in writes) == 1
            assert sum(url.endswith(change_path+'/commit') for url in writes) == 2
            dialog.get_by_role('button', name='关闭', exact=True).last.click()
            for _ in range(100):
                response = api.get('/api/documents/' + fixture['document_id']); response.raise_for_status()
                saved = response.json()
                if saved['state_version'] == 1: break
                page.wait_for_timeout(100)
            assert saved['state_version'] == 1 and saved['head_revision_id'] != fixture['base_revision_id']
            expect(scene).to_have_attribute('data-revision', saved['head_revision_id'], timeout=90000)
            assert page.evaluate('window.__contractCanvas===document.querySelector("[data-testid=document-scene] canvas")')
            expect(page.get_by_role('region', name='对话中的模型预览')).to_be_visible()
            page.get_by_role('button', name='更多工具', exact=True).click()
            expect(page.locator('#workspace-actions').get_by_role('status')).to_have_text('文档已同步')
            expect(page.locator('#workspace-actions').get_by_role('button', name='机械设计', exact=True)).to_be_visible()
            page.keyboard.press('Escape')
            page.get_by_role('button', name='展开模型', exact=True).click()
            page.get_by_role('button', name='进入工程编辑', exact=True).click()
            expect(scene.locator('canvas')).to_be_visible()
            assert page.evaluate('window.__contractCanvas===document.querySelector("[data-testid=document-scene] canvas")')
            for name in ('属性', '检查', '版本', '导出'):
                page.get_by_role('button', name=name, exact=True).click()
                expect(page.locator('.ww-inspector-pane:visible')).to_have_count(1)
                assert page.evaluate('window.__contractCanvas===document.querySelector("[data-testid=document-scene] canvas")')
                page.get_by_role('button', name='返回 Agent', exact=True).click()
            page.get_by_role('button', name='返回对话', exact=True).click()
            expect(page.get_by_role('region', name='对话中的模型预览').locator('canvas')).to_be_visible()
            assert page.evaluate('window.__contractCanvas===document.querySelector("[data-testid=document-scene] canvas")')
            # StrictMode may cancel the first fetch and start another. Keep just
            # this revision offline until we have checked the failed preview.
            scene_route = f"**/api/documents/{fixture['document_id']}/scenes/{saved['head_revision_id']}"
            page.route(scene_route, lambda route: route.abort('connectionreset'))
            with page.expect_request(scene_route):
                page.reload()
            preview_error = page.get_by_role('alert').filter(has_text='模型已生成，预览加载失败')
            expect(preview_error).to_be_visible(timeout=30000)
            expect(card.locator('.ww-saved-mark')).to_have_count(1)
            quick = page.get_by_role('button', name='快捷导出', exact=True)
            expect(quick).to_be_disabled()
            expect(quick).to_have_attribute('title', '模型预览加载失败')
            expect(page.locator('.ww-feature-link')).to_have_count(0)
            assert 'Failed to fetch' not in page.locator('body').inner_text()
            page.screenshot(path=str(out/'preview-failed.png'))
            page.unroute(scene_route)
            with page.expect_response(scene_route, timeout=90000) as reloaded_scene:
                preview_error.get_by_role('button', name='重新加载模型').click()
            assert reloaded_scene.value.ok
            expect(page.get_by_test_id('document-scene')).to_have_attribute('data-revision', saved['head_revision_id'], timeout=90000)
            expect(preview_error).to_have_count(0)
            expect(quick).to_be_enabled(timeout=15000)
            assert api.get('/api/documents/'+fixture['document_id']).raise_for_status().json()['state_version']==1
            page.set_viewport_size({'width':390,'height':844})
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            assert not errors, errors
            page.screenshot(path=str(out/'saved-mobile.png'), animations='disabled')
            expect(card.locator('.ww-saved-mark')).to_have_count(1)
            page.set_viewport_size({'width':1440,'height':1000})
            page.get_by_role('button', name=rollback_title, exact=False).first.click()
            expect(card).to_have_attribute('data-task-id', rollback['workflow_id'], timeout=30000)
            expect(card.locator('.ww-saved-mark')).to_have_count(1)
            expect(scene).to_have_attribute('data-revision', rollback_revision, timeout=90000)
            page.set_viewport_size({'width':390,'height':844})
            api.post(rollback_path+'/rollback', json={'note':'跨客户端回滚验证'}).raise_for_status()
            expect(card).to_contain_text('版本已回滚', timeout=15000)
            expect(card.locator('.ww-saved-mark')).to_have_count(0)
            expect(page.locator('.ww-inline-model-title')).to_have_count(0)
            assert api.get(rollback_path).raise_for_status().json()['status']=='rolled_back'
            current = api.get('/api/documents/' + fixture['document_id']).raise_for_status().json()
            assert current['head_revision_id'] == saved['head_revision_id'] and current['features']
            assert not errors,errors
            page.screenshot(path=str(out/'rolled-back-mobile.png'))
            (out/'report.json').write_text(json.dumps({'passed':True,'fixture':fixture,'saved_revision':saved['head_revision_id'],'real_kernel':True,'real_auth':True,'same_canvas':True,'review_draft_without_write':True,
                'resume_accepted':True,'commit_response_lost':True,'preview_reloaded':True,
                'remote_rollback_synced':True,'page_errors':errors},indent=2))
            print('BROWSER CONTRACT PASSED')
        except BaseException:
            (out/'failure.txt').write_text(page.locator('body').inner_text())
            page.screenshot(path=str(out/'failure.png'))
            raise
        finally:
            page.context.tracing.stop(path=str(out/'trace.zip'))
            browser.close()
