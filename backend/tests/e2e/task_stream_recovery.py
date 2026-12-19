"""Fault-only task stream checks, run separately from the native save assertions."""
import json
import re
import time

from playwright.sync_api import expect


def check_stream_recovery(page, web, fixture, revision):
    """Use a real saved document. Intercept new modeling requests in this tab only."""
    sockets, messages, probes, cancels, retries, reads = [], [], [], [], [], []
    branch = fixture['document_id']
    project = fixture['project_id']
    task = 'stream-fault-1'

    def session(ws):
        server = ws.connect_to_server()

        def forward(raw):
            request = json.loads(raw)
            if request['type'] != 'user_message':
                server.send(raw)
                return
            messages.append(request)
            receipt = dict(workflow_run_id=task, status='pending', project_id=project,
                           branch_id=branch, panel_id=request['panel_id'],
                           expected_base_revision_id=revision, submission_id=request['idempotency_key'])
            ws.send(json.dumps({'type':'task_submitted', 'data':receipt}))
            # Neither an old acknowledgment nor an old rejection may replace this run.
            ws.send(json.dumps({'type':'task_submitted', 'data':{**receipt,
                                'submission_id':'old', 'workflow_run_id':'other'}}))
            ws.send(json.dumps({'type':'generation_result', 'data':{
                'success':False, 'submission_id':'old', 'panel_id':request['panel_id'],
                'submission_outcome':'rejected', 'error':{'type':'Other', 'message':'stale'}}}))

        ws.on_message(forward)

    def next_stream():
        deadline = time.monotonic() + 12
        while not sockets and time.monotonic() < deadline:
            page.wait_for_timeout(50)
        assert sockets, 'Task stream did not connect'
        return sockets.pop(0)

    def snapshot(status, sequence):
        return dict(id=task, project_id=project, kind='mcad.agent.v2.modify',
                    request_payload=dict(branch_id=branch, operation='modify',
                                         objective=messages[-1]['text'], expected_base_revision_id=revision),
                    status=status, last_event_sequence=sequence)

    def send_snapshot(stream, status, sequence):
        stream.send(json.dumps({'type':'task_snapshot', 'data':snapshot(status, sequence)}))

    def probe(route):
        probes.append(route.request.url)
        route.fulfill(json=snapshot('timed_out', 1))

    def cancel(route):
        cancels.append(route.request.url)
        if len(cancels) == 1:
            route.abort('connectionreset')
        else:
            route.fulfill(json={'workflow_run_id':task, 'status':'cancellation_requested'})

    page.route_web_socket(re.compile(r'/ws/[^/]+$'), session)
    page.route_web_socket(re.compile('/ws/tasks/stream-fault-'), lambda ws: sockets.append(ws))
    page.route('**/api/tasks/stream-fault-1/snapshot', probe)
    page.route('**/api/tasks/stream-fault-2/cancel', cancel)
    page.route('**/api/tasks/stream-fault-2/retry', lambda route: retries.append(route))
    page.goto(web)
    page.get_by_role('button', name=fixture['title'], exact=False).first.click()
    card = page.get_by_test_id('authoritative-task')
    expect(card).to_have_attribute('data-task-phase', 'saved', timeout=30000)
    expect(page.get_by_role('button', name='快捷导出', exact=True)).to_be_enabled(timeout=60000)
    composer = page.get_by_role('textbox', name='询问 Agent')
    submit = page.get_by_role('button', name='发送需求', exact=True)
    composer.fill('修改底板厚度，保留孔径')
    submit.click()
    stream = next_stream()
    send_snapshot(stream, 'running', 0)
    expect(card).to_have_attribute('data-task-id', task)
    expect(card).to_have_attribute('data-task-phase', 'running')
    # The server is silent, including heartbeats. Only its GET response can time out the task.
    expect(card).to_contain_text('任务执行超时', timeout=42000)
    assert len(probes) == len(messages) == 1
    replay = next_stream()
    assert 'after_sequence=0' in replay.url
    send_snapshot(replay, 'timed_out', 1)
    replay.send(json.dumps({'type':'task_event', 'data':{'sequence':1, 'workflow_run_id':task,
                            'event_type':'step.state_changed', 'payload':{}}}))
    replay.send(json.dumps({'type':'task_stream_complete', 'data':{
        'workflow_run_id':task, 'last_event_sequence':1, 'status':'timed_out'}}))

    task = 'stream-fault-2'
    composer.fill('继续增加两个孔')
    submit.click()
    choice = page.get_by_role('group', name='确认本次操作')
    expect(choice).to_be_visible()
    assert len(messages) == 1 and not retries
    choice.get_by_role('button', name='发送新需求').click()
    stream = next_stream()
    assert messages[-1]['text'] == '继续增加两个孔'
    send_snapshot(stream, 'running', 0)
    stop = page.get_by_role('button', name='取消任务', exact=True)
    expect(stop).to_be_enabled()
    triple_click = 'el=>{el.click();el.click();el.click()}'
    stop.evaluate(triple_click)
    expect(card).to_contain_text('未确认取消请求')
    assert len(cancels) == 1
    stop.click()
    expect(stop).to_be_disabled()
    send_snapshot(stream, 'cancelled', 1)
    expect(card).to_have_attribute('data-task-phase', 'cancelled')
    expect(card.get_by_role('alert')).to_have_count(0)
    expect(card.get_by_text('错误码与调用详情')).to_have_count(0)
    assert len(cancels) == 2

    composer.fill('继续')
    submit.click()
    choice.get_by_role('button', name='重试原任务').evaluate(triple_click)
    expect(composer).to_be_disabled()
    page.wait_for_timeout(300)
    assert len(retries) == 1
    page.on('request', lambda r: reads.append(r) if r.url.endswith('/api/documents/'+branch) else None)
    retries[0].fulfill(status=409, json={'detail':{'code':'retry_base_conflict'}})
    verify = page.get_by_role('button', name='核对原需求', exact=True)
    expect(verify).to_be_enabled(timeout=12000)
    expect(card.get_by_role('button', name='重试本次任务')).to_have_count(0)
    verify.click()
    expect(page.get_by_role('region', name='执行前需求确认')).to_be_visible()
    assert reads and len(messages) == 2 and len(retries) == 1
