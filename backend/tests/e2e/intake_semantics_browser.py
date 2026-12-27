"""Browser input -> production planner admission -> real CAD -> commit/reload.

Only provider proposals are controlled. No API, workflow, validation, storage,
review or scene response is replaced. This is not a live AI benchmark.
"""
import asyncio
from contextlib import asynccontextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
from uuid import UUID, uuid4
from zipfile import ZipFile

import httpx
from playwright.async_api import async_playwright, expect
from sqlalchemy import text

from app.db import close_database, tenant_transaction
from app.domain.identity import user_principal
from app.execution.composition import get_execution_backend
from app.temporal_client import get_temporal_client
from app.workers.workflow_worker import build_agent_v2_workflow_worker, build_workflow_worker
from tests.intake_semantics import intake_case, IntakeSemanticsRequirements, IntakeSemanticsOperations
from tests.rectangular_assembly import assembly_case, AssemblyRequirements, AssemblyOperations
from tests.e2e.runtime_fixture import wait_for_task


@asynccontextmanager
async def intake_worker(client, planner, operations, name):
    from tests.constraint_incident import historical_planner_protocol
    from tests.intake_semantics import reviewed_bracket_provider

    current = name == 'motor_bracket'
    options = {}
    if current:
        options['durable_visual'] = reviewed_bracket_provider(planner)
    with nullcontext() if current else historical_planner_protocol():
        async with build_agent_v2_workflow_worker(client, backend=get_execution_backend(),
                durable_planner=planner, freecad_operations=operations, **options):
            yield


async def verify_manual_basis(page):
    objective, basis = intake_case('cube')
    previews = []
    def observe(request):
        if request.url.endswith('/requirements/preview'):
            previews.append(request.url)
    page.on('request', observe)
    try:
        await page.get_by_role('button', name='新建设计', exact=True).click()
        await page.get_by_role('textbox', name='工程需求', exact=True).fill(objective)
        switch = page.get_by_role('switch', name='验收', exact=True)
        await expect(switch).not_to_be_checked()
        await switch.press('Space')
        await expect(switch).to_be_checked()
        await page.get_by_role('button', name='补充设计依据', exact=True).click()
        intake = page.get_by_role('region', name='执行前需求确认', exact=True)
        dimensions = intake.get_by_role('textbox', name='关键尺寸依据', exact=True)
        await expect(dimensions).to_have_value('')
        await dimensions.fill(basis.dimensions)
        await expect(dimensions).to_have_value(basis.dimensions)
        await expect(intake.get_by_role('checkbox', name='确认仅生成概念外形', exact=True)).not_to_be_checked()
        await intake.get_by_role('button', name='返回修改', exact=True).click()
        await expect(switch).to_be_checked()
        assert not previews
    finally:
        page.remove_listener('request', observe)


async def verify_manufacturing_release(page, api, path, document, name, out):
    def wait(workflow):
        with httpx.Client(base_url=api.base_url, headers=api.headers, trust_env=False) as client:
            return wait_for_task(client, workflow, accept_confirmation=True)

    revision = document['head_revision_id']
    evidence_ids = []
    if name == 'motor_bracket':
        request = {'idempotency_key': str(uuid4()), 'expected_revision_id': revision,
            'expected_state_version': document['state_version'], 'task': {'kind': 'native_measure',
            'component_name': 'BaseDriver0', 'other_component_name': 'Bracket',
            'measurement': 'axial_sweep_intersection', 'travel_mm': 48}}
        measure_id = (await api.post(path+'/engineering', json=request)).raise_for_status().json()['workflow_run_id']
        assert (await asyncio.to_thread(wait, measure_id))['status'] == 'succeeded'
        measured = (await api.get(path+'/engineering/'+measure_id)).raise_for_status().json()['report']
        assert measured['value'] == 0 and measured['travel_mm'] == 48
        load_case = json.loads((Path(__file__).parents[1]/'fixtures/native_use_cases/bracket_load_case.json').read_text())
        analysis = await api.post(path+'/engineering', json={**request, 'task':load_case, 'idempotency_key':str(uuid4())})
        analysis_id = analysis.raise_for_status().json()['workflow_run_id']
        calculated = await asyncio.to_thread(wait, analysis_id)
        assert calculated['status'] == 'succeeded', calculated.get('error_message')
        result = (await api.get(path+'/engineering/'+analysis_id)).raise_for_status().json()
        assert result['source_revision_id'] == revision and result['report']['force_balance_relative_error'] < 1e-4
        evidence_ids = [measure_id, analysis_id]
    else:
        prompt = '把正面三道褶皱收成一道，左下摆再打开一些，保留 60 mm 方口和封底。'
        card = page.locator('[data-testid=authoritative-task]:visible')
        previous = await card.get_attribute('data-task-id')
        await page.get_by_role('textbox',name='询问 Agent',exact=True).fill(prompt)
        await page.get_by_role('switch', name='验收', exact=True).click()
        await page.get_by_role('button',name='发送需求',exact=True).click()
        await expect(card).not_to_have_attribute('data-task-id',previous)
        approval = page.get_by_role('group',name='服务端执行计划确认')
        await expect(approval).to_be_visible(timeout=90000)
        await approval.get_by_role('button',name='确认并继续',exact=True).click()
        await expect(card).to_have_attribute('data-task-phase','candidate',timeout=300000)
        edit = await card.get_attribute('data-task-id')
        result = await asyncio.to_thread(wait, edit)
        assert result['status'] == 'succeeded', (result['status'],result.get('error_code'),result.get('error_message'))
        request = result['request_payload']
        assert request['objective'] == prompt and request['expected_base_revision_id'] == revision
        change = '/api/change-sets/'+result['change_set']['id']
        for action in ('accept','commit'):
            (await api.post(change+'/'+action,json={'note':'核对局部褶皱与开口参数。'})).raise_for_status()
        updated = (await api.get(path)).raise_for_status().json()
        parameters = {p['id']:p['value'] for f in updated['features'] for p in f['parameters']}
        assert parameters['FrontFolds.Spread'] == 0 and parameters['LeftHem.Opening'] == 6
        assert updated['head_revision_id'] != revision
        revision = updated['head_revision_id']
    await page.reload()
    await expect(page.get_by_test_id('document-scene')).to_have_attribute('data-revision',revision,timeout=90000)
    await page.get_by_role('button',name='展开模型',exact=True).click()
    await page.get_by_role('button',name='进入工程编辑',exact=True).click()
    await page.get_by_role('button',name='版本',exact=True).click()
    await page.locator('summary',has_text='分支与发布').click()
    panel = page.get_by_test_id('document-releases')
    await panel.locator('summary',has_text='版本发布与 BOM').click()
    await panel.get_by_role('textbox',name='发布名称').fill(name+'-'+uuid4().hex[:8])
    if evidence_ids:
        for evidence_id in evidence_ids:
            await panel.locator(f'input[data-evidence="{evidence_id}"]').check()
    else:
        await panel.get_by_label('附带 FDM 参考切片',exact=False).check()
    async with page.expect_response(lambda r:r.url.endswith('/releases') and r.request.method=='POST') as submitted:
        await panel.get_by_role('button',name='创建不可变发布').click()
    response = await submitted.value
    assert response.status == 202, await response.text()
    release = (await response.json())['release_id']
    result = panel.get_by_test_id('release-result')
    await expect(result).to_have_attribute('data-release',release,timeout=180000)
    async with page.expect_download() as download:
        await result.get_by_role('button',name='下载完整发布包').click()
    destination = out/(name+'.zip')
    await (await download.value).save_as(destination)
    expected = (await api.get(path+'/releases/'+release)).raise_for_status().json()
    assert hashlib.sha256(destination.read_bytes()).hexdigest() == expected['artifacts']['engineering_bundle']['sha256']
    with ZipFile(destination) as bundle:
        manifest = json.loads(bundle.read('manifest.json'))
        assert manifest['source']['revision_id'] == revision and bundle.testzip() is None
        if evidence_ids:
            assert manifest['export_scope'] == ['Bracket'] and bundle.read('design.draft.pdf').startswith(b'%PDF-')
            assert set(evidence_ids) == {item['workflow_run_id'] for item in manifest['engineering_artifacts']}
            handoff = json.loads(bundle.read('engineering-handoff.json'))
            assert handoff['manufacturing_profile']['min_end_mill_diameter_mm'] == 6
        else:
            slicing = json.loads(bundle.read('slicing-report.json'))
            assert slicing['source'] == manifest['source'] and slicing['layers'] == 800
            assert hashlib.sha256(bundle.read('reference-preview.gcode')).hexdigest() == slicing['gcode_sha256']
    await page.screenshot(path=str(out/(name+'-release.png')))
    await page.get_by_role('button',name='返回对话',exact=True).click()
    return {'release_id': release, 'revision_id': revision, 'bundle_sha256': expected['artifacts']['engineering_bundle']['sha256']}


async def main(names=('fdm','diameter','assembly','passage','cube','cube_split','chinese_box','sphere_bounds','cylinder_bounds',
                      'source_global','source_global_split','source_design_global','motor_bracket','draped_vase')):
    private = json.loads(Path(os.environ['CAD_NATIVE_E2E_PRIVATE']).read_text())
    out = Path(os.environ['CAD_BROWSER_REPORT_ROOT'])/'browser-intake-semantics'
    out.mkdir(parents=True, exist_ok=False)
    owner = user_principal(private['owner']['user']['id'])
    errors, cases = [], []
    client = await get_temporal_client()
    async with build_workflow_worker(client, backend=get_execution_backend()), async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True, args=['--use-gl=angle','--use-angle=swiftshader','--enable-unsafe-swiftshader'])
        page = await browser.new_page(viewport={'width':1440,'height':1000})
        await page.context.tracing.start(screenshots=True,snapshots=True)
        page.on('pageerror',lambda error: errors.append(str(error)))
        try:
            await page.goto(os.environ['CAD_NATIVE_E2E_WEB'])
            await page.locator('#account').fill(private['owner']['phone'])
            await page.locator('#password').fill(private['owner']['password'])
            await page.locator('button[type=submit]').click()
            await verify_manual_basis(page)
            for name in names:
                objective,basis = assembly_case() if name == 'assembly' else intake_case(name)
                if name == 'assembly':
                    planner, operations = AssemblyRequirements(), AssemblyOperations()
                else:
                    inspect_fillet = name == 'motor_bracket'
                    planner = IntakeSemanticsRequirements(name, inspect_fillet=inspect_fillet)
                    operations = IntakeSemanticsOperations(name, inspect_fillet=inspect_fillet)
                direct = name in {'motor_bracket', 'draped_vase'}
                if direct:
                    objective, answer = objective.split('。', 1)
                    if name == 'motor_bracket':
                        planner.question = '底座固定孔之间的距离、轴心高度及可用的立铣刀直径是多少？'
                    else:
                        objective = '我想打印一个方口空心花器。筒身带有模拟布料垂落的纵向褶皱，底部随褶皱自然分开，仿佛一块布包裹方筒垂坠而下，软硬质感形成有趣反差。'
                        planner.question = '外摆分开时，内腔底部也要开口还是要保留封底？你希望方口有多宽、花器有多高？'
                async with intake_worker(client, planner, operations, name):
                    await page.get_by_role('button',name='新建设计',exact=True).click()
                    await page.get_by_role('textbox',name='工程需求',exact=True).fill(objective)
                    await page.get_by_role('switch',name='验收',exact=True).click()
                    if direct:
                        if name == 'draped_vase':
                            await page.get_by_role('combobox',name='制造方式',exact=True).select_option('fdm-pla')
                        await page.get_by_role('button',name='开始创建',exact=True).click()
                        await expect(page.get_by_role('textbox',name='回答设计问题').first).to_be_visible(timeout=90000)
                        await expect(page.get_by_text('等待回答设计问题',exact=True).first).to_be_visible()
                        if name == 'motor_bracket':
                            await expect(page.get_by_text('31 × 31 mm',exact=True).first).to_be_visible()
                            await expect(page.get_by_text('4 × M3',exact=True).first).to_be_visible()
                            await expect(page.get_by_role('link',name='规格图').first).to_have_attribute('href','https://www.omc-stepperonline.com/download/17HS19-2004S1.pdf')
                        waiting = page.locator('[data-testid=authoritative-task]:visible')
                        waiting_id = await waiting.get_attribute('data-task-id')
                        if name == 'motor_bracket':
                            async with httpx.AsyncClient(base_url=os.environ['CAD_NATIVE_E2E_URL'],trust_env=False,
                                    headers={'Authorization':'Bearer '+private['owner']['token']}) as api:
                                task_url = '/api/tasks/'+waiting_id
                                snapshot = (await api.get(task_url+'/snapshot')).raise_for_status().json()
                                question = snapshot['confirmation']
                                assert question['reason'] == planner.question and 'plan_hash' not in question
                                assert not snapshot['artifacts'] and not snapshot['change_set']
                                async with tenant_transaction(owner.tenant_id, owner.principal_id) as conn:
                                    jobs = (await conn.execute(text("SELECT status, lease_until FROM model_jobs WHERE workflow_run_id=:id"),
                                                               {'id':UUID(waiting_id)})).all()
                                    assert jobs and all(status == 'succeeded' and lease is None for status, lease in jobs)
                                    assert not await conn.scalar(text('SELECT 1 FROM cad_operations WHERE id=:id'),
                                                                 {'id':UUID(waiting_id)})
                                for key, note, status in [('0'*64, answer, 409), (question['question_id'], ' ', 422)]:
                                    response = await api.post(task_url+'/confirmation', json={'accepted':True, 'note':note, 'question_id':key})
                                    assert response.status_code == status, response.text
                        await page.reload()
                        if name == 'motor_bracket':
                            await expect(page.get_by_role('button', name='另开任务').first).to_be_visible(timeout=30000)
                            await expect(waiting).to_have_attribute('data-task-id', waiting_id)
                            await page.get_by_role('textbox', name='询问 Agent', exact=True).first.fill(answer)
                            await page.get_by_role('button', name='提交补充', exact=True).first.click()
                        else:
                            await page.get_by_role('textbox',name='回答设计问题').first.fill(answer)
                            await page.get_by_role('button',name='回答并继续').first.click()
                    else:
                        await page.get_by_role('button',name='补充设计依据',exact=True).click()
                        intake = page.get_by_role('region',name='执行前需求确认',exact=True)
                        dimensions = intake.get_by_role('textbox',name='关键尺寸依据',exact=True)
                        await expect(dimensions).to_have_value('')
                        if basis.design_scope == 'physical_fit':
                            await intake.get_by_role('combobox',name='建模范围').select_option('physical_fit')
                        await dimensions.fill(basis.dimensions)
                        # Consent remains available with complete dimensions and
                        # does not erase them or silently opt in on submission.
                        consent = intake.get_by_role('checkbox',name='确认仅生成概念外形',exact=True)
                        await expect(consent).not_to_be_checked()
                        await consent.check()
                        await expect(intake.get_by_role('textbox',name='关键尺寸依据',exact=True)).to_have_value(basis.dimensions)
                        if name != 'assembly':
                            await consent.uncheck()
                        await intake.get_by_role('button',name='按概念外形继续' if name == 'assembly' else '确认并执行',exact=True).click()
                    card = page.locator('[data-testid=authoritative-task]:visible')
                    await expect(card).to_have_attribute('data-task-phase','candidate',timeout=300000)
                    workflow_id = await card.get_attribute('data-task-id')
                    async with tenant_transaction(owner.tenant_id,owner.principal_id) as conn:
                        saved = await conn.scalar(text('SELECT request_payload FROM workflow_runs WHERE id=:id'),{'id':UUID(workflow_id)})
                        report = await conn.scalar(text("SELECT evidence FROM agent_validation_evidence WHERE workflow_run_id=:id AND gate='geometry' ORDER BY created_at DESC LIMIT 1"),{'id':UUID(workflow_id)})
                        if name == 'motor_bracket':
                            measured = (await conn.execute(text("SELECT evidence FROM agent_validation_evidence WHERE workflow_run_id=:id AND gate='dfm' ORDER BY created_at"), {'id': UUID(workflow_id)})).scalars().all()
                            # Advisory DFM must report the incompatibility without
                            # silently changing the submitted design to a larger radius.
                            assert [row['metrics']['min_internal_radius_mm'] for row in measured] == [2]
                            assert [row['outcome'] for row in measured] == ['failed']
                            assert 'cnc_min_fillet' in json.dumps(measured[0])
                            assert operations.repairs == 0
                    assert saved['objective'] == objective
                    if direct:
                        assert not (saved.get('operation_context') or {}).get('requirement_basis')
                        assert workflow_id == waiting_id
                        assert answer in report['acceptance_contract']['objective']
                    else:
                        assert saved['operation_context']['requirement_basis']['dimensions'] == basis.dimensions
                        assert saved['operation_context']['requirement_basis']['concept_acknowledged'] is (name == 'assembly')
                    assert report['outcome'] == 'passed'
                    async with httpx.AsyncClient(base_url=os.environ['CAD_NATIVE_E2E_URL'],trust_env=False,
                            headers={'Authorization':'Bearer '+private['owner']['token']}) as api:
                        path = '/api/documents/'+saved['branch_id']
                        assert (await api.get(path)).raise_for_status().json()['head_revision_id'] == saved['expected_base_revision_id']
                        await card.locator('summary').filter(has_text='检查结果（').click()
                        await card.get_by_role('button',name='查看检查对象、版本与规则',exact=True).first.click()
                        if name in {'fdm','assembly'}:
                            await expect(card.get_by_test_id('engineering-verification-notice').filter(has_text='实际成品性能尚未')).to_have_count(1)
                            assert not report['acceptance_contract']['verification_limits']
                            if name == 'assembly':
                                await expect(card.get_by_test_id('engineering-verification-notice').filter(has_text='防护等级尚未通过实物')).to_have_count(1)
                                isolation=card.get_by_test_id('engineering-measurement').filter(has_text='mounting_holes_isolated')
                                await expect(isolation).to_contain_text('满足')
                                await expect(isolation).not_to_contain_text('1 mm')
                                await expect(card.get_by_test_id('engineering-measurement').filter(has_text='groove_depth')).to_contain_text('1.5 mm')
                        elif name in {'motor_bracket','draped_vase'}:
                            profile = saved.get('manufacturing_profile') or {}
                            rows = card.get_by_test_id('engineering-measurement')
                            if name == 'motor_bracket':
                                assert 'min_end_mill_diameter_mm' not in profile
                                planned = (await api.get('/api/tasks/'+workflow_id+'/snapshot')).raise_for_status().json()
                                state = planned['agent']['plan']['design_brief']['design_state']
                                assert [row['text'] for row in state['inputs']] == [objective, answer]
                                refs = planned['agent']['plan']['design_brief']['part_references']
                                assert [ref['designation'] for ref in refs] == ['17HS19-2004S1'] and refs[0]['mount_pitch_mm'] == [31, 31]
                                candidate = planned['change_set']['candidate_revision_id']
                                profile = (await api.get(path+'/revisions/'+candidate)).raise_for_status().json()['manufacturing_profile']
                                assert (profile['process'],profile['material'],profile['min_end_mill_diameter_mm']) == ('cnc','6061',6)
                                await expect(rows.filter(has_text='轴心距底座安装面').first).to_contain_text('目标：35 mm；实测：35 mm')
                            else:
                                candidate = (await api.get('/api/tasks/'+workflow_id+'/snapshot')).raise_for_status().json()['change_set']['candidate_revision_id']
                                profile = (await api.get(path+'/revisions/'+candidate)).raise_for_status().json()['manufacturing_profile']
                                assert profile['process'] == 'fdm' and profile['nozzle_diameter_mm'] == 0.4
                                await expect(rows.filter(has_text='sealed_cavity').first).to_contain_text('目标：满足；实测：满足')
                        elif name == 'passage':
                            measured = card.get_by_test_id('engineering-measurement').filter(has_text='hole_through')
                            await expect(measured).to_contain_text('目标：贯通；实测：贯通')
                            criteria = {c['check_id']:c['kind'] for c in report['acceptance_contract']['checks']}
                            through = [e for e in report['acceptance']['evidence'] if criteria[e['check_id']] == 'hole_through']
                            assert len(through) == 1 and through[0]['measured'] == [1]
                        elif name.startswith('cube') or name in {'sphere_bounds', 'cylinder_bounds'}:
                            kind = name.split('_')[0]+'_shape'
                            await expect(card.get_by_test_id('engineering-measurement').filter(has_text=kind)).to_contain_text('目标：满足；实测：满足')
                            if name.startswith('cube'):
                                await expect(card.get_by_test_id('engineering-measurement').filter(has_text='cube_edge')).to_contain_text('25 mm' if name == 'cube_split' else '100 mm')
                        elif name == 'chinese_box':
                            for value in (100, 200, 300):
                                await expect(card.get_by_test_id('engineering-measurement').filter(has_text=f'{value} mm')).to_have_count(1)
                        elif name.startswith('source_'):
                            for kind, value in [('cylinder_radius', 20), ('cylinder_height', 25)]:
                                await expect(card.get_by_test_id('engineering-measurement').filter(has_text=kind).first).to_contain_text(f'{value} mm')
                        else:
                            await expect(card.get_by_test_id('engineering-measurement').filter(has_text='40 mm')).to_have_count(1)
                        await card.get_by_role('button',name='审阅候选与参数变化',exact=True).click()
                        review = page.get_by_role('dialog',name='变更审查',exact=True)
                        await review.get_by_role('textbox',name='审查意见').fill('确认独立几何测量；打印性能、实物适配及视觉尚未验证。')
                        await review.get_by_role('button',name='应用修改',exact=True).click()
                        await expect(review.get_by_text('审查状态：committed',exact=True)).to_be_visible(timeout=30000)
                        await review.get_by_role('button',name='关闭',exact=True).last.click()
                        document = (await api.get(path)).raise_for_status().json()
                        assert document['head_revision_id'] != saved['expected_base_revision_id']
                        await page.reload()
                        await expect(page.get_by_test_id('document-scene')).to_have_attribute('data-revision',document['head_revision_id'],timeout=90000)
                        snapshot = (await api.get(f'/api/tasks/{workflow_id}/snapshot')).raise_for_status().json()
                        reloaded_basis = (snapshot['request_payload'].get('operation_context') or {}).get('requirement_basis')
                        if direct:
                            assert reloaded_basis is None
                        else:
                            assert reloaded_basis['dimensions'] == basis.dimensions
                        if name.startswith('source_'):
                            card = page.locator('[data-testid=authoritative-task]:visible')
                            await card.locator('summary').filter(has_text='检查结果（').click()
                            await card.get_by_role('button',name='查看检查对象、版本与规则',exact=True).first.click()
                            for kind, value in [('cylinder_radius', 20), ('cylinder_height', 25)]:
                                await expect(card.get_by_test_id('engineering-measurement').filter(has_text=kind).first).to_contain_text(f'{value} mm')
                        if name.startswith('cube') or name in {'sphere_bounds', 'cylinder_bounds'}:
                            card = page.locator('[data-testid=authoritative-task]:visible')
                            await card.locator('summary').filter(has_text='检查结果（').click()
                            await card.get_by_role('button',name='查看检查对象、版本与规则',exact=True).first.click()
                            await expect(card.get_by_test_id('engineering-measurement').filter(has_text=name.split('_')[0]+'_shape')).to_contain_text('目标：满足；实测：满足')
                        if name in {'fdm','assembly','passage'}:
                            card = page.locator('[data-testid=authoritative-task]:visible')
                            await card.locator('summary').filter(has_text='检查结果（').click()
                            await card.get_by_role('button',name='查看检查对象、版本与规则',exact=True).first.click()
                            if name == 'passage':
                                await expect(card.get_by_test_id('engineering-measurement').filter(has_text='hole_through')).to_contain_text('目标：贯通；实测：贯通')
                            else:
                                await expect(card.get_by_test_id('engineering-verification-notice').filter(has_text='实际成品性能尚未')).to_have_count(1)
                            if name == 'assembly':
                                await expect(card.get_by_test_id('engineering-measurement').filter(has_text='mounting_holes_isolated')).to_contain_text('满足')
                        release = await verify_manufacturing_release(page,api,path,document,name,out) if name in {'motor_bracket','draped_vase'} else {}
                    assert operations.calls == (2 if direct else 1)
                    assert len(planner.provider.requests) == (5 if name == 'motor_bracket' else 1)
                    cases.append({'case':name,'workflow_id':workflow_id,'review_commit_reload':True, **release})
                    await page.screenshot(path=str(out/(name+'-reloaded.png')))
            assert not errors,errors
            (out/'report.json').write_text(json.dumps({'passed':True,'cases':cases,'source_dimensions_preserved':True,
                'unverified_performance_visible_after_reload':True,'assembly_relationships_visible':True,
                'manufacturing_releases_downloaded':sum('release_id' in row for row in cases),
                'provider':'controlled-proposals','page_errors':errors},ensure_ascii=False,indent=2))
        except BaseException:
            await page.screenshot(path=str(out/'failure.png'))
            (out/'failure.txt').write_text(await page.locator('body').inner_text())
            raise
        finally:
            await page.context.tracing.stop(path=str(out/'trace.zip'))
            await browser.close()
    await close_database()
    print('INTAKE SEMANTICS BROWSER PASSED')


if __name__ == '__main__':
    asyncio.run(main())
