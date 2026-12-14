"""Reuse a successful PR regression only for its exact two-parent merge."""
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
from zipfile import BadZipFile, ZipFile


def api(endpoint, *, binary=False):
    command = ['gh', 'api', f"repos/{os.environ['GITHUB_REPOSITORY']}/{endpoint}"]
    for attempt in range(3):
        try:
            data = subprocess.run(command, capture_output=True, check=True, timeout=20).stdout
            return data if binary else json.loads(data)
        except subprocess.SubprocessError:
            if attempt == 2:
                raise


def verified_source(run):
    """The PR head SHA is not the tested SHA. Read the receipt checked by its gate."""
    run_id, attempt = run['id'], run['run_attempt']
    prefix = f'actions/runs/{run_id}'
    jobs = api(f'{prefix}/attempts/{attempt}/jobs?per_page=100')['jobs']
    gate, = [job for job in jobs if job['name'] == 'Required regression gate']
    if gate['conclusion'] != 'success' or not any(
        step['name'] == 'Require every job, test identity and receipt' and step['conclusion'] == 'success'
        for step in gate['steps']
    ):
        raise ValueError('missing successful regression gate')
    name = f'cad-ci-evidence-architecture-contract-{run_id}-{attempt}'
    artifact, = api(f'{prefix}/artifacts?name={name}')['artifacts']
    if artifact['name'] != name or artifact['expired'] or artifact['size_in_bytes'] > 1_000_000:
        raise ValueError('invalid PR evidence')
    data = api(f"actions/artifacts/{artifact['id']}/zip", binary=True)
    if artifact['digest'] != 'sha256:' + hashlib.sha256(data).hexdigest():
        raise ValueError('PR evidence digest mismatch')
    with ZipFile(BytesIO(data)) as archive:
        receipt = json.loads(archive.read('architecture-contract/job.json'))
    if (receipt['job'] != 'architecture-contract' or receipt['run_id'] != str(run_id)
            or receipt['run_attempt'] != str(attempt) or not re.fullmatch('[0-9a-f]{40}', receipt['source_sha'])):
        raise ValueError('wrong PR evidence owner or attempt')
    return api('git/commits/' + receipt['source_sha'])


def matches_merge(commit, tree, parents):
    return commit['tree']['sha'] == tree and [p['sha'] for p in commit['parents']] == parents


def find_run(event, sha, repo):
    if event.get('forced') or event['ref'] not in ('refs/heads/main', 'refs/heads/master'):
        return
    tree, *parents = subprocess.check_output(
        ['git', 'show', '-s', '--format=%T %P', sha], text=True,
    ).split()
    if len(parents) != 2 or parents[0] != event['before'] or sha != event['after']:
        return
    head = parents[1]
    prs = api(f'commits/{sha}/pulls')
    if not any(pr['merged_at'] and pr['merge_commit_sha'] == sha
               and pr['base']['ref'] == event['ref'].removeprefix('refs/heads/')
               and pr['head']['sha'] == head and pr['head']['repo']['full_name'] == repo
               for pr in prs):
        return
    runs = api(f'actions/workflows/ci.yml/runs?event=pull_request&head_sha={head}&per_page=1')
    run, = runs['workflow_runs']
    if (run['event'] == 'pull_request' and run['path'] == '.github/workflows/ci.yml'
            and run['head_repository']['full_name'] == repo and run['head_sha'] == head
            and run['conclusion'] == 'success' and matches_merge(verified_source(run), tree, parents)):
        return run['id']


if __name__ == '__main__':
    try:
        push = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text())
        result = find_run(push, os.environ['GITHUB_SHA'], os.environ['GITHUB_REPOSITORY'])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, BadZipFile) as error:
        print(f'PR evidence unavailable ({type(error).__name__}). Running full regression.')
        result = None
    if result:
        print(f'Identical tested merge from PR regression {result}.')
        with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
            print(f'verified_run={int(result)}', file=output)
    else:
        print('No verified identical merge. Running full regression.')
