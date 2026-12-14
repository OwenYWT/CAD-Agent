"""Partition complete CI suites on isolated runners, keeping replay fixtures together."""
from itertools import cycle

CORE = ('replay', 'a', 'b', 'c')
BROWSER = ('intake', 'delivery')
SHARDS = {'mcad-core': CORE, 'browser-e2e': BROWSER}

# The API compatibility suite produces McadCheckWorkflow. Keep it, the durable
# V1 path and both sides of the V2 model-job patch on one Temporal server.
REPLAY_SEEDS = {
    'test_real_plan_model_validate_confirmation_export_and_replay',
    'test_agent_v2_confirmed_plan_seals_reviewable_candidate',
    'test_agent_v2_visual_mismatch_repairs_and_revalidates_geometry',
    'test_native_reference_survives_checkpoint_commit_reload_and_selected_modify',
}
DELIVERY = {
    'browser-hole-populations', 'native-parameters', 'browser-product',
    'browser-acceptance-followup', 'draft-reconciliation', 'work-order',
}


def core_groups(nodes):
    if len(nodes) != len(set(nodes)):
        raise ValueError('duplicate durable test identity in collection')
    groups = {name: [] for name in CORE}
    # Replay also runs the API suite, native contracts and released histories.
    # Its remaining budget is about one third of each other runner's (run 49133926267).
    slots = cycle(('replay', *CORE[1:], *CORE[1:], *CORE[1:]))
    for node in nodes:
        file, test = node.split('::', 1)
        temporal = file == 'tests/integration/test_temporal_mcadd_workflow.py'
        target = next(slots) if temporal and test.split('[')[0] not in REPLAY_SEEDS else 'replay'
        groups[target].append(node)
    return groups


def physical_jobs(jobs):
    return [f'{job}-{s}' if s else job for job in jobs for s in SHARDS.get(job, ('',))]


def shard_reports(reports):
    """Expand the existing mandatory evidence list without weakening any contract."""
    result = {}
    for path, contract in reports.items():
        job = contract['job']
        if job not in SHARDS:
            result[path] = contract
            continue
        relative = path.removeprefix(job + '/')
        for shard in SHARDS[job]:
            owner = f'{job}-{shard}'
            part = dict(contract, job=owner)
            if job == 'mcad-core':
                if relative == 'durable-core.xml':
                    part['shard'] = shard
                elif shard != 'replay':
                    if relative != 'steps.json':
                        continue
                    part['steps'] = ['durable-core']
            elif relative != 'steps.json':
                delivery = relative.split('/')[0] in DELIVERY
                if delivery != (shard == 'delivery'):
                    continue
            result[f'{owner}/{relative}'] = part
    return result
