"""Run frozen live cases through a bounded provider gateway; no PR secrets."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scripts.ci.live_budget import BudgetExceeded, Limits, MonthLedger, RunBudget, S3Store
from scripts.ci.live_gateway import create_app, bounded_payload
from scripts.ci.require_test_report import validate


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=('preflight', 'run'))
    parser.add_argument('--report', type=Path)
    parser.add_argument('--suite', choices=('all', 'mainline'), default='all')
    args = parser.parse_args()
    limits = Limits.environment()
    bounded_payload({'model':limits.model}, limits)
    for key in ('DEEPSEEK_API_KEY', 'CAD_EVAL_PROVIDER_URL', 'CAD_EVAL_LEDGER_ENDPOINT',
                'CAD_EVAL_LEDGER_BUCKET', 'CAD_EVAL_LEDGER_ACCESS_KEY', 'CAD_EVAL_LEDGER_SECRET_KEY'):
        if not os.environ.get(key):
            raise ValueError('live evaluation is unconfigured: ' + key)
    if os.environ['CAD_EVAL_PROVIDER_URL'].rstrip('/') not in {'https://api.deepseek.com', 'https://api.deepseek.com/v1'}:
        raise ValueError('DeepSeek HTTPS provider endpoint required')
    if limits.reservation > limits.run:
        raise BudgetExceeded('one conservative model call exceeds the run limit')
    if args.mode == 'preflight':
        print('Live limits/credentials configured; no model request made.')
        return
    if args.report is None:
        parser.error('--report required')
    args.report.mkdir(parents=True, exist_ok=False)
    identity = os.environ['GITHUB_RUN_ID']+'-'+os.environ['GITHUB_RUN_ATTEMPT']
    ledger = MonthLedger(S3Store(), 'cad-evals/budgets/'+datetime.now(timezone.utc).strftime('%Y-%m')+'.json', limits.currency, limits.month)
    ledger.update(identity, limits.run)
    budget = RunBudget(limits)
    catalog = json.loads((ROOT/'docs/architecture/ci-live-cases.json').read_text())
    nodes = catalog['node_ids'] if args.suite=='all' else catalog['mainline_node_ids']
    passed = False
    import uvicorn
    failures = []
    app = create_app(budget, os.environ['CAD_EVAL_PROVIDER_URL'], os.environ['DEEPSEEK_API_KEY'], failures)
    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=18777, log_level='warning', access_log=False))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            if not thread.is_alive():
                raise RuntimeError('budget gateway failed to start')
            threading.Event().wait(.05)
        if not server.started:
            raise RuntimeError('budget gateway did not start')
        env = dict(os.environ, APP_ENVIRONMENT='test', DEEPSEEK_API_KEY='local-budget-gateway',
            LLM_BASE_URL='http://127.0.0.1:18777/v1', LLM_PROVIDER='deepseek',
            LLM_MODEL=limits.model, VISION_MODEL=limits.model, CAD_AGENT_TEST_REAL_FREECAD_AGENT='1',
            CAD_CONSTRAINT_LIVE_REPAIR='1', RUN_REAL_FREECAD_AGENT='1', RUN_REAL_FREECAD='1',
            DASHSCOPE_API_KEY='', AZURE_OPENAI_API_KEY='', CAD_CONSTRAINT_REPORT=str(args.report/'constraint-chain'),
            CAD_MAINLINE_EVAL_REPORT=str(args.report/'mainline'), CAD_AGENT_TEST_EVIDENCE_DIR=str(args.report/'cad-artifacts'))
        with (args.report/'live.log').open('w') as log:
            process = subprocess.run([sys.executable, '-m', 'pytest', '-p', 'scripts.ci.pytest_contract', *nodes,
                '-q', '--junitxml='+str(args.report/'live.xml')], cwd=ROOT/'backend', env=env, stdout=log, stderr=subprocess.STDOUT)
        if process.returncode:
            raise RuntimeError('live provider cases failed; inspect live.log')
        validate(args.report/'live.xml', nodes)
        if not budget.records or failures:
            raise RuntimeError('live cases did not complete within the provider budget')
        passed = True
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        settled = False
        if not thread.is_alive():
            try:
                ledger.update(identity, budget.charged, settle=True)
                settled = True
            except (ValueError, OSError, ClientError) as error:
                failures.append('monthly ledger: '+type(error).__name__)
        # If a gateway is still active, retain the complete monthly reservation.
        (args.report/'usage.json').write_text(json.dumps({'schema_version': 'cad-eval-usage.v1',
            'passed': passed and settled, 'monthly_settled': settled, 'source_sha': os.environ['GITHUB_SHA'],
            'finished_at': datetime.now(timezone.utc).isoformat(),
            'currency': limits.currency, 'run_id': identity, 'model': limits.model,
            'suite':args.suite, 'node_ids':nodes,
            'charged_or_reserved': str(budget.charged), 'run_limit': str(limits.run),
            'monthly_reservation': str(limits.run), 'calls': budget.records,
            'budget_failures': failures, 'prices_are_configured_not_invoices': True}, indent=2))
        if passed and not settled:
            raise RuntimeError('live cases passed but monthly budget evidence could not be settled')


if __name__ == '__main__':
    main()
