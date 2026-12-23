"""Guard the complete regression partition and the narrow post-merge fast path."""
import json

import pytest

from scripts.architecture.check_boundaries import structural_violations
from scripts.ci.require_regression import ROOT, required_jobs
from scripts.ci.require_test_report import required_cases, validate_durable_shard
from scripts.ci.shards import BROWSER, CORE, REPLAY_SEEDS, core_groups, physical_jobs, shard_reports
from scripts.ci.verified_merge import matches_merge


def test_core_is_disjoint_includes_new_cases_and_retains_replay_seeds():
    nodes = required_cases('durable-core') + ['new.py::test_added']
    groups = core_groups(nodes)
    assert all(groups.values())
    assert sorted(node for group in groups.values() for node in group) == sorted(nodes)
    assert REPLAY_SEEDS <= {node.split('::')[-1] for node in groups['replay']}
    with pytest.raises(ValueError, match='duplicate'):
        core_groups(nodes + nodes[:1])


def test_durable_receipt_requires_the_full_inventory_and_only_owned_tests(tmp_path):
    nodes = required_cases('durable-core')
    groups = core_groups(nodes)
    inventory = tmp_path / 'durable-inventory.json'
    report = tmp_path / 'durable-core.xml'
    inventory.write_text(json.dumps(nodes[:-1]))
    with pytest.raises(ValueError, match='incomplete'):
        validate_durable_shard(report, 'a')
    inventory.write_text(json.dumps(nodes))
    from xml.etree import ElementTree as ET
    suite = ET.Element('testsuite')
    for node in groups['a']:
        case = ET.SubElement(suite, 'testcase')
        ET.SubElement(ET.SubElement(case, 'properties'), 'property', name='ci_nodeid', value=node)
    ET.ElementTree(suite).write(report)
    assert validate_durable_shard(report, 'a') == len(groups['a'])
    with pytest.raises(ValueError, match='missing mandatory'):
        validate_durable_shard(report, 'b')
    ET.SubElement(suite, 'testcase', name='foreign')
    ET.ElementTree(suite).write(report)
    with pytest.raises(ValueError, match='outside'):
        validate_durable_shard(report, 'a')


def test_file_owners_detect_deleted_files_and_allow_owned_test_scripts(tmp_path):
    source = "backend/tests/e2e/owned.py"
    config = {"file_owners": {source: "test"}, "modules": {"test": {}}}
    assert f"stale-ownership|{source}" in structural_violations(tmp_path, config)
    path = tmp_path / source
    path.parent.mkdir(parents=True)
    path.touch()
    assert structural_violations(tmp_path, config) == {}


def test_each_original_report_has_an_owner_and_each_shard_has_receipts():
    config = json.loads((ROOT / 'docs/architecture/modules.json').read_text())
    reports = config['required_runtime_reports']
    parts = shard_reports(reports)
    assert {item['job'] for item in parts.values()} == set(physical_jobs(config['required_ci_jobs']))
    for path, contract in reports.items():
        job, suffix = path.split('/', 1)
        owners = CORE if job == 'mcad-core' else BROWSER if job == 'browser-e2e' else ()
        names = [f'{job}-{s}/{suffix}' for s in owners] or [path]
        matches = [parts[name] for name in names if name in parts]
        assert len(matches) == (len(names) if suffix in ('steps.json', 'durable-core.xml') else 1)
        assert any(dict(item, job=job) == contract for item in matches if 'shard' not in item) or (
            suffix == 'durable-core.xml' and {item['shard'] for item in matches} == set(CORE)
        )


def test_reuse_requires_identical_tree_and_both_ordered_parents():
    commit = {'tree': {'sha': 'tree'}, 'parents': [{'sha': 'base'}, {'sha': 'head'}]}
    assert matches_merge(commit, 'tree', ['base', 'head'])
    assert not matches_merge(commit, 'changed', ['base', 'head'])
    for parents in (['head', 'base'], ['new-base', 'head'], ['base'], ['base', 'other']):
        assert not matches_merge(commit, 'tree', parents)


def test_reuse_cannot_bypass_pr_rerun_or_any_failure():
    quick = ['backend', 'frontend', 'architecture-contract']
    jobs = quick + ['build-images', 'mcad-core']
    results = {job: {'result': 'success' if job in quick else 'skipped'} for job in jobs}
    with pytest.raises(ValueError, match='incomplete regression'):
        required_jobs(results, jobs, 'push', '1')
    results['architecture-contract']['outputs'] = {'verified_run': '123'}
    assert required_jobs(results, jobs, 'push', '1') == quick
    for event, attempt in [('pull_request', '1'), ('push', '2'), ('merge_group', '1'), ('workflow_dispatch', '1')]:
        with pytest.raises(ValueError, match='invalid regression reuse'):
            required_jobs(results, jobs, event, attempt)
    for job in jobs:
        with pytest.raises(ValueError):
            required_jobs({**results, job: dict(results[job], result='failure')}, jobs, 'push', '1')
