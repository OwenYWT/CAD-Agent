"""Three-way semantic evidence from immutable revision checkpoints."""

from app.services.document_rebase import ParameterRebaseConflict, prove_independent_parameter_edit


def common_ancestor(nodes, left, right):
    def parents(revision):
        if revision not in nodes:
            raise ValueError('分支历史不完整，无法确认共同修订')
        node = nodes[revision]
        return {key for key in (node['parent_revision_id'], node.get('fork_source'), node.get('merge_source')) if key}

    def ancestors(start):
        seen, stack = set(), [start]
        while stack:
            revision = stack.pop()
            if revision not in seen:
                seen.add(revision)
                stack.extend(parents(revision))
        return seen

    shared = ancestors(left) & ancestors(right)
    if not shared:
        raise ValueError('分支没有可确认的共同修订')
    # Common ancestry is transitively closed. Every non-maximal shared
    # revision is a direct parent of at least one other shared revision.
    candidates = shared - {parent for key in shared for parent in parents(key)}
    if len(candidates) != 1:
        raise ValueError('存在多个同等共同修订或历史有环，无法自动确定合并基准')
    return candidates.pop()


def semantic_changes(before, after):
    old = {f['id']: f for f in before['features'] if f['kernel_name'] != 'CADAgentLedger'}
    new = {f['id']: f for f in after['features'] if f['kernel_name'] != 'CADAgentLedger'}
    changes = []
    for key in sorted(old.keys() | new.keys()):
        left, right = old.get(key), new.get(key)
        feature = right or left
        if left is None or right is None:
            changes.append({'feature_id':key, 'kernel_name':feature['kernel_name'], 'label':feature['label'],
                'kind':'added' if left is None else 'removed', 'fields':[]})
            continue
        fields = []
        for name in ('type','dependencies','parameters','geometry_sha256','global_placement','sketch_constraints_sha256','instance','role','intent'):
            if left.get(name) != right.get(name):
                fields.append({'name':name, 'before':left.get(name), 'after':right.get(name)})
        if fields:
            changes.append({'feature_id':key, 'kernel_name':feature['kernel_name'], 'label':feature['label'],
                'kind':'changed', 'fields':fields})
    return changes


def parameter_merge_proposal(nodes, common, source_revision, before, source, target):
    """Require a typed parameter-only source path; geometry similarity is insufficient."""
    touched = set(); seen = set(); current = source_revision
    while current != common:
        if current in seen or current not in nodes:
            raise ParameterRebaseConflict('来源修订路径无法确认')
        seen.add(current); node = nodes[current]
        if node.get('fork_source'):
            current = node['fork_source']; continue
        payload = node.get('arguments') or {}
        restore = payload.get('revision_restore') or {}
        if node.get('fork_workflow') and node.get('source_workflow_run_id') == node['fork_workflow'] and (
            (payload.get('operation_context') or {}).get('rule') == 'explicit_branch_fork'
            and restore.get('source_revision_id') == str(node.get('branch_source_revision'))
        ):
            current = node['parent_revision_id']; continue
        modification = payload.get('structured_modification') or {}
        updates = modification.get('parameter_updates') or []
        if not updates or modification.get('native_edits') or node.get('action') != 'parameters.update':
            raise ParameterRebaseConflict('来源包含非参数操作，无法证明可自动合并；可审阅后采用来源分支几何')
        touched.update(update['parameter_id'] for update in updates)
        current = node['parent_revision_id']
    values = lambda state: {p['id']:p for f in state['features'] for p in f['parameters']}
    a, b, c = values(before), values(source), values(target)
    if a.keys() != b.keys():
        raise ParameterRebaseConflict('来源参数结构发生变化')
    updates = []
    for key in sorted(a):
        if a[key]['value'] == b[key]['value']:
            continue
        if key not in touched or not b[key]['editable']:
            raise ParameterRebaseConflict('参数变化缺少可执行操作证据')
        if key not in c:
            raise ParameterRebaseConflict(f'目标已删除参数 {key}')
        if b[key]['value'] != c[key]['value']:
            updates.append({'parameter_id':key, 'value':b[key]['value']})
    if not updates:
        return {'updates':[], 'proof':None, 'reason':'来源没有尚未应用的参数变更'}
    proof = prove_independent_parameter_edit(before, target, updates)
    return {'updates':updates, 'proof':proof, 'reason':None}
