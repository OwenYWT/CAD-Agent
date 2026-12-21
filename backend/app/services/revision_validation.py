"""Bound Agent DFM context to the exact revision's selected, sealed evidence."""
from uuid import UUID

from sqlalchemy import text

from app.contracts.feature_patterns import select_bores
from app.execution.canonical import canonical_sha256


async def revision_dfm_summary(connection, document_id: UUID, revision_id: UUID) -> dict:
    unavailable = {"status": "unavailable", "revision_id": str(revision_id),
                   "reason": "no_verified_dfm_evidence_for_revision"}
    manifest = await connection.scalar(text("SELECT manifest FROM project_revisions WHERE id=:rev AND branch_id=:doc"),
        {"rev": revision_id, "doc": document_id})
    if not manifest:
        return unavailable
    gates = [g for g in (manifest.get("validation") or {}).get("gates", []) if g.get("gate") == "dfm"]
    selected = {m["staging_manifest_id"] for m in manifest.get("selected_manifests", [])}
    if len(gates) != 1:
        return unavailable
    gate = gates[0]
    row = (await connection.execute(text("SELECT * FROM agent_validation_evidence WHERE id=:id AND gate='dfm'"),
        {"id": UUID(gate["evidence_id"])})).mappings().one_or_none()
    if row is None or str(row["staging_manifest_id"]) not in selected:
        raise ValueError("DFM evidence is not bound to the revision's selected model")
    if row["evidence_hash"] != gate["evidence_hash"] or canonical_sha256(row["evidence"]) != row["evidence_hash"]:
        raise ValueError("DFM evidence integrity mismatch")
    report = row["evidence"]
    return {"status": row["outcome"], "revision_id": str(revision_id), "evidence_id": str(row["id"]),
            "policy_hash": report.get("policy_hash"), "issues": list(report.get("issues") or [])[:12],
            "violations": list(report.get("violations") or [])[:12]}


def _measured_pattern(check, details):
    """Carry the actual placement of a fully identified bore group into local edits."""
    pattern = check.pattern.model_dump(mode='json', exclude_none=True)
    if pattern['feature'] != 'bore' or not pattern.get('count') or not details.get('observations'):
        return pattern
    tolerance = details['numerical_tolerance_mm']
    rows = select_bores(pattern, details['observations'], tolerance)
    if (len(rows) != pattern['count'] or any(abs(r['axis'][2]-1) > tolerance for r in rows)
            or len({tuple(r['center']) for r in rows}) != len(rows)):
        return pattern
    if not pattern.get('centers'):
        pattern['centers'] = [r['center'] for r in rows]
    for key in ('depth', 'diameter', 'entrance', 'through'):
        value = rows[0].get(key)
        if value is not None and all(r.get(key) == value for r in rows):
            pattern.setdefault(key, value)
    return pattern


async def revision_geometry_baseline(connection, document_id: UUID, revision_id: UUID) -> dict | None:
    """Read the sealed revision's independent measurements, never model labels."""
    manifest = await connection.scalar(text('SELECT manifest FROM project_revisions WHERE id=:rev AND branch_id=:doc'),
                                      {'rev': revision_id, 'doc': document_id})
    if not manifest:
        return None
    selected = {m['staging_manifest_id'] for m in manifest.get('selected_manifests', [])}
    gates = [g for g in (manifest.get('validation') or {}).get('gates', []) if g.get('gate') == 'geometry']
    # An assembly needs part-specific identities, not a guessed aggregate value.
    if len(gates) != 1:
        return None
    gate = gates[0]
    row = (await connection.execute(text("SELECT * FROM agent_validation_evidence WHERE id=:id AND gate='geometry'"),
                                    {'id': UUID(gate['evidence_id'])})).mappings().one_or_none()
    if row is None or str(row['staging_manifest_id']) not in selected:
        raise ValueError('Geometry baseline does not belong to the selected revision')
    if row['evidence_hash'] != gate['evidence_hash'] or canonical_sha256(row['evidence']) != row['evidence_hash']:
        raise ValueError('Geometry baseline evidence integrity mismatch')
    report = row['evidence']
    contract, measurements = report.get('acceptance_contract'), report.get('acceptance')
    if row['outcome'] != 'passed' or not contract or not measurements:
        return None
    from app.contracts.acceptance_v2 import decode_acceptance
    from app.contracts.acceptance import AcceptanceMeasurements, acceptance_outcome
    parsed = decode_acceptance(contract)
    measured = AcceptanceMeasurements.model_validate(measurements)
    if measured.contract_sha256 != parsed.digest() or acceptance_outcome(parsed, measured.evidence) != 'passed':
        raise ValueError('Geometry baseline is not bound to its sealed acceptance contract')
    by_id = {c.check_id: c for c in parsed.checks}
    steps = [a for a in report.get('artifacts', []) if a['format'] == 'step' and a.get('solid_count') == 1]
    bounds = steps[0].get('bounds_mm') if len(steps) == 1 else None
    return {'revision_id': str(revision_id), 'evidence_id': str(row['id']),
        'evidence_sha256': row['evidence_hash'], 'acceptance_digest': parsed.digest(),
        'artifact_sha256s': [a['sha256'] for a in report.get('artifacts', [])],
        'bounds_mm': bounds, 'volume_mm3': steps[0].get('volume_mm3') if len(steps) == 1 else None,
        'measurements': [{'kind': by_id[r.check_id].kind, 'scope': by_id[r.check_id].scope.model_dump(mode='json'),
                          'check_id': r.check_id, 'values': list(r.measured),
                          **({'pattern': _measured_pattern(by_id[r.check_id], r.details)}
                             if by_id[r.check_id].kind == 'feature_pattern' else {})}
                         for r in measured.evidence if r.outcome == 'passed' and by_id[r.check_id].required]}


async def revision_design_history(connection, tenant_id, project_id, revision_id):
    """Use the selected immutable source, following explicit restore/parameter operations.

    Old documents have no design snapshot. Recover their recorded inputs without
    trusting an inferred plan or lending authority to an artifact's labels.
    """
    edits = []
    visited = set()
    base_formats = None
    while revision_id is not None:
        if revision_id in visited:
            raise ValueError('cyclic design history')
        visited.add(revision_id)
        row = (await connection.execute(text("""
            SELECT r.manifest, w.id AS run_id, w.request_payload
            FROM project_revisions r
            LEFT JOIN change_sets c ON c.tenant_id=r.tenant_id AND c.candidate_revision_id=r.id
            LEFT JOIN workflow_runs w ON w.tenant_id=r.tenant_id
              AND w.id=COALESCE(r.source_workflow_run_id,c.source_workflow_run_id)
            WHERE r.id=:id AND r.tenant_id=:tenant AND r.project_id=:project
        """), dict(id=revision_id, tenant=tenant_id, project=project_id))).mappings().one_or_none()
        if not row:
            raise ValueError('design source revision unavailable')
        manifest = row['manifest'] or {}
        if base_formats is None:
            base_formats = {a['artifact_kind'] for a in manifest.get('artifacts', [])}
        if manifest.get('design_state'):
            state = manifest['design_state']
            if canonical_sha256(state) != manifest.get('design_state_sha256'):
                raise ValueError('design state integrity mismatch')
            return state, list(reversed(edits)), base_formats
        request = row['request_payload'] or {}
        if restore := request.get('revision_restore'):
            revision_id = UUID(restore['source_revision_id'])
            continue
        if modification := request.get('structured_modification'):
            # A local undo needs the actual prior values, including edits made
            # outside chat. Only expose the checks sealed with this exact pair.
            validation = manifest.get('validation') or {}
            hashes = validation.get('modification_state_sha256')
            if hashes:
                states = [a['sha256'] for a in manifest['artifacts'] if a['artifact_kind'] == 'state']
                if hashes['base'] != modification['expected_state_sha256'] or states != [hashes['candidate']]:
                    raise ValueError('parameter history does not match the saved revision')
                changes = [c for c in validation['modification_checks']
                           if c['kind'] == 'parameter_updates' and c['status'] == 'passed']
                if changes:
                    modification = {**modification, 'revision_id': str(revision_id),
                                    'verified_parameter_changes': changes}
            edits.append(('edit', modification))
        elif not (request.get('operation_context') or {}).get('native_import'):
            answers = list(request.get('clarifications') or [])
            if row['run_id']:
                from app.domain.design_state import confirmed_design_answers
                events = await connection.execute(text('''
                    SELECT event_type, payload FROM task_events WHERE workflow_run_id=:run AND tenant_id=:tenant
                     AND event_type IN ('agent.requirements.question','workflow.confirmed') ORDER BY sequence
                '''), dict(run=row['run_id'], tenant=tenant_id))
                answers.extend(confirmed_design_answers(events))
            edits.extend(('answer', turn) for turn in reversed(answers))
            if basis := (request.get('operation_context') or {}).get('requirement_basis'):
                edits.append(('basis', basis))
            if objective := request.get('objective') or manifest.get('objective'):
                edits.append(('user', objective))
        if request.get('operation') != 'modify':
            break
        source = (request.get('operation_context') or {}).get('source_candidate_revision_id')
        source = source or manifest.get('base_revision_id') or request.get('expected_base_revision_id')
        revision_id = UUID(source) if source else None
    return None, list(reversed(edits)), base_formats
