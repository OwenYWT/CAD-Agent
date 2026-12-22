"""Independent native checks for a backend-owned constraint repair contract."""
from __future__ import annotations

from copy import deepcopy
from fractions import Fraction
from pathlib import Path
import json
import shutil
import tempfile

from freecad_failure_snapshot import constraint_records, digest, geometry_snapshot, sketch_snapshot
from freecad_constraint_relationships import (
    TOLERANCE, arc_projections, deserialize_row, measured, relation_rows, satisfies, native_args,
)
from freecad_sketch_diagnostics import diagnose_sketch
from freecad_state_projector import project_parameters


class ConstraintVerificationError(RuntimeError):
    code = 'constraint_repair_verification_failed'

    def __init__(self, message, *, details=None, code=None):
        super().__init__(message)
        self.details = details or {}
        if code:
            self.code = code


def validate_baseline(plan, contract, checkpoint_hash, acceptance_hash):
    if (contract.get('schema_version') != 'constraint-repair-contract.v1'
            or contract.get('execution_plan_hash', contract.get('result_plan_hash')) != digest(plan)
            or contract.get('execution_checkpoint_hash', contract.get('checkpoint_hash')) != checkpoint_hash
            or contract.get('acceptance_hash') != acceptance_hash
            or digest(contract.get('acceptance')) != acceptance_hash):
        raise ConstraintVerificationError('repair contract baseline or frozen acceptance does not match')
    # Inspect each independently stored source/proposal pair. The current input
    # may be a later checkpoint continuation; that identity is separately bound above.
    for item in contract['patches']:
        patch, source = item['patch'], item['source_plan']
        if digest(patch) != item['patch_hash'] or digest(source) != patch['plan_hash']:
            raise ConstraintVerificationError('constraint patch history failed integrity verification')
        if any(change['action'] not in {'add', 'delete', 'replace'} for change in patch['changes']):
            raise ConstraintVerificationError('repair contains an unsupported mutation')


def _current_rules(sketch, specification):
    by_id = {row['logical_id']: row['index'] for row in constraint_records(sketch)}
    rules, equations, references = [], [], []
    for original in specification['constraints']:
        rule = deepcopy(original)
        index = by_id.get(rule['logical_id'], rule.get('native_index'))
        if index is None:
            raise ConstraintVerificationError(f"constraint identity is missing: {sketch.Name}/{rule['logical_id']}")
        args = rule['args']
        constraint = sketch.Constraints[index]
        actual_args = native_args({'type': constraint.Type, 'first': constraint.First,
            'first_position': constraint.FirstPos, 'second': constraint.Second,
            'second_position': constraint.SecondPos, 'value': constraint.Value})
        if actual_args is None or any(actual_args[key] != args.get(key) for key in ('kind', 'first', 'second')):
            raise ConstraintVerificationError('native constraint type or geometry references differ from the protected contract')
        if args.get('value_mm') is not None:
            args['value_mm'] = float(sketch.Constraints[index].Value)
            if bool(sketch.getDriving(index)) != bool(args.get('driving', True)):
                raise ConstraintVerificationError('driving/reference state differs from the protected contract')
        rows = relation_rows(args, specification['construction_geometry'])
        if rows is None:
            raise ConstraintVerificationError('native relationship proof is unavailable')
        rules.append((rule, index, rows))
        if args.get('driving', True):
            for row_index, row in enumerate(rows):
                equations.append(row); references.append((rule['logical_id'], row_index))
    return rules, equations, references


def validate_sketch(sketch, specification, *, nominal):
    diagnosis = diagnose_sketch(sketch)
    if diagnosis['constraint_status'] != 'fully_constrained':
        raise ConstraintVerificationError(f'{sketch.Name} is not completely and consistently constrained: {diagnosis}')
    actual = geometry_snapshot(sketch)
    if nominal:
        expected = specification['construction_geometry']
        if len(actual) != len(expected):
            raise ConstraintVerificationError('constraint repair changed sketch geometry count')
        for old, new in zip(expected, actual):
            if old['type'] != new['type'] or bool(old.get('construction')) != bool(new.get('construction')):
                raise ConstraintVerificationError('constraint repair changed geometry type or construction state')
            if 'sweep_rad' in old and abs(new['last_parameter'] - new['first_parameter'] - old['sweep_rad']) > TOLERANCE:
                raise ConstraintVerificationError('native arc sweep differs from the protected boundary')
            for field in ('start', 'end', 'center', 'radius_mm'):
                if field not in old:
                    continue
                a = old[field] if isinstance(old[field], list) else [old[field]]
                b = new.get(field)
                b = b if isinstance(b, list) else [b]
                if len(a) != len(b) or any(y is None or abs(x-y) > TOLERANCE for x, y in zip(a, b)):
                    raise ConstraintVerificationError(f'constraint repair changed declared construction geometry: {sketch.Name}/{old["index"]}/{field}')
    rules, equations, refs = _current_rules(sketch, specification)
    for rule, _, rows in rules:
        if not all(satisfies(row, actual) for row in rows):
            raise ConstraintVerificationError(f'constraint relation does not hold in native geometry: {rule["logical_id"]}')
    projections = None
    for proof in specification['derivations']:
        target = deserialize_row(proof['target'])
        value = Fraction(0)
        terms = {}
        for support in proof['supports']:
            if 'arc' in support:
                if projections is None:
                    projections = dict(arc_projections(specification['construction_geometry'], equations))
                row = projections.get(tuple(support['arc']))
                if row is None or not satisfies(row, actual):
                    raise ConstraintVerificationError('arc endpoint no longer follows the retained drivers')
            else:
                key = (support['logical_id'], support['row'])
                if key not in refs:
                    raise ConstraintVerificationError('derived relationship lost its supporting constraint')
                row = equations[refs.index(key)]
            weight = Fraction(support['coefficient'])
            value += weight * row['value']
            for variable, coefficient in row['terms'].items():
                terms[variable] = terms.get(variable, 0) + weight * coefficient
        if {k: v for k, v in terms.items() if v} != target['terms']:
            raise ConstraintVerificationError('relationship certificate is not mathematically valid')
        if nominal and abs(float(value - target['value'])) > TOLERANCE:
            raise ConstraintVerificationError('derived nominal dimension differs from its original requirement')
        if abs(float(measured(target, actual) - value)) > TOLERANCE:
            raise ConstraintVerificationError('parameter coupling does not hold in native geometry')
    return {'sketch': sketch.Name, 'degrees_of_freedom': diagnosis['degrees_of_freedom'],
            'checked_constraints': len(rules), 'derived_relationships': len(specification['derivations'])}


def _profile_intersections(sketch):
    """Bounded native evidence in sketch-local coordinates; never an acceptance substitute."""
    edges = [(i, geometry.toShape()) for i, geometry in enumerate(sketch.Geometry)
             if not sketch.getConstruction(i)]
    result, checked = [], 0
    for position, (i, first) in enumerate(edges):
        for j, second in edges[position + 1:]:
            if checked >= 4096 or len(result) >= 16:
                return {'intersections': result, 'complete': False, 'pairs_checked': checked}
            checked += 1
            common = first.common(second)
            if common.Edges and sum(edge.Length for edge in common.Edges) > TOLERANCE:
                result.append({'geometry_indices': [i, j], 'kind': 'overlap'})
                continue
            distance, points, _ = first.distToShape(second)
            if distance > TOLERANCE:
                continue
            for a, b in points:
                if (any((a-v.Point).Length <= TOLERANCE for v in first.Vertexes)
                        and any((b-v.Point).Length <= TOLERANCE for v in second.Vertexes)):
                    continue  # Ordinary adjacent endpoints are valid.
                result.append({'geometry_indices': [i, j], 'kind': 'crossing_or_t_junction',
                               'point_local_mm': [a.x, a.y, a.z]})
    return {'intersections': result, 'complete': True, 'pairs_checked': checked}


def validate_profile(sketch, *, closed, shape=None):
    import Part
    def invalid(reason, message):
        evidence = {}
        try:
            evidence['profile_intersections_json'] = json.dumps(_profile_intersections(sketch))
        except Exception as exc:
            evidence['intersection_diagnostic_error'] = type(exc).__name__
        return ConstraintVerificationError(message, code='profile_geometry_invalid', details={
            'object': sketch.Name, 'stage': 'profile_topology', 'reason': reason,
            'closed_profile': closed, **evidence})
    shape = sketch.Shape if shape is None else shape
    if shape.isNull() or not shape.isValid() or not shape.Edges:
        raise invalid('invalid_shape', f'{sketch.Name} has no valid downstream profile')
    wires = list(shape.Wires)
    if not wires or sum(len(w.Edges) for w in wires) != len(shape.Edges):
        raise invalid('disconnected_edges', f'{sketch.Name} profile contains disconnected edges')
    if closed and any(not wire.isClosed() for wire in wires):
        raise invalid('open_profile', f'{sketch.Name} requires closed profile wires')
    if closed:
        # A closed Sketcher wire can still cross itself. Pad may silently split
        # it into multiple solids; validate the actual planar region first.
        try:
            faces = [Part.Face(wire) for wire in wires]
            region = Part.makeFace(wires, 'Part::FaceMakerBullseye')
            for face in [*faces, region]:
                if not face.isValid():
                    raise ValueError('self-intersecting or invalid planar region')
                if face.check(True):
                    raise ValueError('planar region failed native topology checks')
        except Exception as exc:
            raise invalid('invalid_planar_region',
                f'{sketch.Name} profile cannot support a valid downstream feature: {exc}') from exc
    if not closed and len(wires) != 1:
        raise invalid('disconnected_path', f'{sketch.Name} sweep path must be connected')
    if not closed:
        try:
            if shape.check(True):
                raise ValueError('path failed native topology checks')
        except Exception as exc:
            raise invalid('invalid_path', f'{sketch.Name} has an invalid sweep path: {exc}') from exc


def before_feature(document, operation, contract):
    args, action = operation['args'], operation['action']
    if not action.startswith('feature.'):
        return
    profiles = list(args.get('profiles') or []) + ([args['profile']] if args.get('profile') else [])
    for name in profiles + ([args['path']] if args.get('path') else []):
        sketch = document.getObject(name)
        if sketch is None or sketch.TypeId != 'Sketcher::SketchObject':
            continue
        if name in contract['sketches']:
            validate_sketch(sketch, contract['sketches'][name], nominal=True)
        validate_profile(sketch, closed=name != args.get('path'))


def validate_consumed_profiles(document):
    """Revalidate native dependencies after edits, API execution and reopening.

    A solved sketch can self-intersect while its dependent feature still reports
    a valid solid. Only consumed profiles are checked: construction sketches may
    legitimately be incomplete between operations.
    """
    import Part
    consumers = {'PartDesign::Pad', 'PartDesign::Pocket', 'PartDesign::Hole',
        'PartDesign::AdditiveLoft', 'PartDesign::SubtractiveLoft',
        'PartDesign::AdditivePipe', 'PartDesign::SubtractivePipe',
        'PartDesign::Revolution', 'PartDesign::Groove'}
    checked = set()
    def links(value):
        if getattr(value, 'TypeId', '') == 'Sketcher::SketchObject':
            yield value, ()
        elif isinstance(value, (tuple, list)):
            if len(value) == 2 and getattr(value[0], 'TypeId', '') == 'Sketcher::SketchObject':
                yield value[0], tuple(name for name in value[1] if name)
            else:
                for item in value:
                    yield from links(item)
    for feature in document.Objects:
        if feature.TypeId not in consumers:
            continue
        for property_name in ('Profile', 'Sections', 'Spine'):
            closed = property_name != 'Spine'
            for sketch, subnames in links(getattr(feature, property_name, None)):
                key = (sketch.Name, subnames, closed)
                if key in checked:
                    continue
                # LinkSub may select only part of a path. Check exactly the
                # consumed edges, not unrelated geometry in the same sketch.
                shape = Part.makeCompound([sketch.getSubObject(name) for name in subnames]) if subnames else None
                if shape is not None:
                    shape = Part.makeCompound([Part.Wire(edges) for edges in Part.sortEdges(shape.Edges)])
                validate_profile(sketch, closed=closed, shape=shape)
                checked.add(key)


def _bodies(document):
    return {obj.Name: len(obj.Shape.Solids) for obj in document.Objects
            if obj.TypeId == 'PartDesign::Body' and not obj.Shape.isNull()}


def downstream_parameters(document, sketches):
    """Use the same editable-parameter contract as the product property editor."""
    affected = set(sketches)
    consumers = {}
    for obj in document.Objects:
        for dependency in getattr(obj, 'OutList', ()):
            consumers.setdefault(dependency.Name, set()).add(obj.Name)
    pending = list(affected)
    while pending:
        for name in consumers.get(pending.pop(), set()) - affected:
            affected.add(name)
            pending.append(name)
    return [{'object': item['object_name'], 'property': item['property_name'],
             'value': item['value'], 'unit': item['unit'], 'property_type': item['property_type']}
            for obj in document.Objects if obj.Name in affected
            for item in project_parameters(obj) if item['editable']]


def _revolve_datum(sketch, args):
    """A point lying on the revolution axis has no independent transverse offset."""
    import FreeCAD as App
    coordinate = args['kind']
    ref = args['first']
    if (coordinate not in {'distance_x', 'distance_y'} or args.get('second') is not None
            or args.get('value_mm') != 0 or ref.get('point_position') not in {1, 2}
            or sketch.getConstruction(ref['geometry_index'])):
        return None
    placement = sketch.getGlobalPlacement()
    direction = placement.Rotation.multVec(App.Vector(1, 0, 0) if coordinate == 'distance_x' else App.Vector(0, 1, 0))
    point = placement.multVec(sketch.getPoint(ref['geometry_index'], ref['point_position']))
    for feature in sketch.InList:
        if feature.TypeId not in {'PartDesign::Revolution', 'PartDesign::Groove'} or feature.Profile[0] != sketch:
            continue
        body = feature.getParentGeoFeatureGroup()
        frame = body.getGlobalPlacement()
        axis = frame.Rotation.multVec(feature.Axis).normalize()
        base = frame.multVec(feature.Base)
        if abs(direction.dot(axis)) > 1e-10 or (point - base).cross(axis).Length > TOLERANCE:
            continue
        # Only an endpoint of a material edge lying along the rotation axis is structural.
        for i, line in enumerate(sketch.Geometry):
            if sketch.getConstruction(i) or line.TypeId != 'Part::GeomLineSegment':
                continue
            ends = [placement.multVec(p) for p in (line.StartPoint, line.EndPoint)]
            if (min((end-point).Length for end in ends) <= TOLERANCE
                    and all((end-base).cross(axis).Length <= TOLERANCE for end in ends)):
                return feature.Name
    return None


def verify_document(document, contract, validate_document, *, max_probes=128, fraction=0.01):
    """Perturb isolated FCStd copies; no probe can mutate the accepted candidate."""
    import FreeCAD as App
    report = {'schema_version': 'constraint-repair-validation.v1', 'status': 'passed',
              'contract_hash': digest(contract), 'sketches': [], 'parameter_probes': []}
    parameters = []
    profile_modes = {}
    for name, specification in contract['sketches'].items():
        sketch = document.getObject(name)
        if sketch is None:
            raise ConstraintVerificationError('repaired sketch disappeared before acceptance')
        report['sketches'].append(validate_sketch(sketch, specification, nominal=True))
        profile_modes[name] = bool(sketch.Shape.Wires) and all(w.isClosed() for w in sketch.Shape.Wires)
        validate_profile(sketch, closed=profile_modes[name])
        by_id = {row['logical_id']: row['index'] for row in constraint_records(sketch)}
        for rule in specification['constraints']:
            if rule['args'].get('value_mm') is None or not rule['args'].get('driving', True):
                continue
            index = by_id.get(rule['logical_id'], rule.get('native_index'))
            if index is None:
                raise ConstraintVerificationError('editable parameter identity is unavailable')
            # Expressions are editable through their own source parameters. Do not
            # pretend an expression-controlled value is independently editable.
            if any(path in {f'Constraints[{index}]', 'Constraints.' + sketch.Constraints[index].Name}
                   for path, _ in sketch.ExpressionEngine):
                continue
            datum = _revolve_datum(sketch, rule['args'])
            if datum is not None:
                report.setdefault('axis_anchors', []).append({'object': name, 'logical_id': rule['logical_id'],
                                                             'revolution': datum, 'value_mm': 0})
                continue
            parameters.append({'object': name, 'constraint': index, 'logical_id': rule['logical_id'],
                               'value': float(sketch.Constraints[index].Value), 'kind': rule['args']['kind']})
    parameters.extend(downstream_parameters(document, contract['sketches']))
    if len(parameters) * 2 > max_probes:
        raise ConstraintVerificationError('parameter verification exceeds the configured native probe budget; not verified')
    if not 0 < fraction < 1:
        raise ConstraintVerificationError('invalid parameter perturbation policy')
    baseline_bodies = _bodies(document)
    with tempfile.TemporaryDirectory(prefix='constraint-parameter-probes-') as folder:
        original_path = Path(folder) / 'baseline.FCStd'
        # saveAs changes FileName, not geometry; probes always open a separate
        # physical file, as FreeCAD returns an existing document for the same path.
        document.saveAs(str(original_path))
        for index, parameter in enumerate(parameters):
            extent = max((abs(value) for specification in contract['sketches'].values()
                for g in specification['construction_geometry'] for key in ('start', 'end', 'center')
                for value in g.get(key, [])), default=1)
            delta = max(abs(parameter['value']) * fraction, extent * fraction if parameter['value'] == 0 else TOLERANCE * 100)
            integer = parameter.get('property_type') in {'App::PropertyInteger', 'App::PropertyIntegerConstraint'}
            if integer:
                delta = max(1, round(delta))
            values = [parameter['value'] - delta, parameter['value'] + delta]
            feature = document.getObject(parameter['object'])
            if parameter.get('property') == 'Angle' and feature.TypeId in {'PartDesign::Revolution', 'PartDesign::Groove'}:
                # A full turn is the upper endpoint. Exercise two distinct legal edits.
                if values[1] > 360:
                    values[1] = parameter['value'] - delta / 2
            for probe_index, value in enumerate(values):
                path = Path(folder) / f'probe-{index}-{probe_index}.FCStd'
                shutil.copyfile(original_path, path)
                probe = App.openDocument(str(path))
                try:
                    obj = probe.getObject(parameter['object'])
                    if 'constraint' in parameter:
                        obj.setDatum(parameter['constraint'], App.Units.Quantity(f'{value} mm'))
                    else:
                        requested = (f"{value} {parameter['unit']}" if parameter.get('unit') else
                                     int(value) if integer else value)
                        setattr(obj, parameter['property'], requested)
                        actual = getattr(obj, parameter['property'])
                        if parameter.get('unit'):
                            actual = actual.getValueAs(parameter['unit'])
                        if abs(float(getattr(actual, 'Value', actual)) - value) > TOLERANCE:
                            raise ConstraintVerificationError('native property clamped the parameter probe; not verified')
                    probe.recompute()
                    validate_document(probe, op_id='constraint-parameter-probe', action='constraint.verify')
                    for name, specification in contract['sketches'].items():
                        validate_sketch(probe.getObject(name), specification, nominal=False)
                        validate_profile(probe.getObject(name), closed=profile_modes[name])
                    if _bodies(probe) != baseline_bodies:
                        raise ConstraintVerificationError('parameter change breaks downstream solid connectivity')
                    report['parameter_probes'].append({**parameter, 'probe_value': value,
                                                       'status': 'passed', 'downstream_recomputed': True})
                except Exception as exc:
                    raise ConstraintVerificationError(
                        f'parameter coupling verification failed for {parameter["object"]}: {exc}',
                        code=('sketch_parameter_dependency_failed' if parameter['object'] in contract['sketches'] else None),
                        details={'object': parameter['object'], 'logical_id': parameter.get('logical_id', ''),
                            'property': parameter.get('property', ''), 'original_value': parameter['value'],
                            'probe_value': value, 'probe_failure': str(exc)[:2000]}) from exc
                finally:
                    App.closeDocument(probe.Name)
                    path.unlink(missing_ok=True)
    # Recheck the original after all probes; no isolated mutation may leak back.
    validate_document(document, op_id='constraint-repair-verified', action='constraint.verify')
    for name, specification in contract['sketches'].items():
        validate_sketch(document.getObject(name), specification, nominal=True)
    return report


def verify_replanned_profile(document, contract, validate_document):
    """Use real constraints and isolated parameter probes on the new boundary."""
    import FreeCAD as App
    name = contract['sketch']
    sketch = document.getObject(name)
    if sketch is None or sketch.TypeId != 'Sketcher::SketchObject':
        raise ConstraintVerificationError('replanned profile is missing')
    native = sketch_snapshot(sketch, contract['execution_checkpoint_hash'])
    rules = []
    for row in native['constraints']:
        args = native_args(row)
        if args is None or row['origin'] == 'unknown':
            raise ConstraintVerificationError('replanned profile has unsupported constraint provenance')
        rules.append({'logical_id': row['logical_id'], 'native_index': row['index'],
                      'args': {**args, 'driving': row['driving']}})
    specification = {'construction_geometry': contract['construction_geometry'], 'constraints': rules, 'derivations': []}
    probe_contract = {'sketches': {name: specification}}
    validate_sketch(sketch, specification, nominal=True)
    validate_profile(sketch, closed=contract['closed_profile'])
    policy = contract['resource_policy']
    result = verify_document(document, probe_contract, validate_document,
        max_probes=policy['max_parameter_probes'], fraction=policy['perturbation_fraction'])
    if not result['parameter_probes']:
        raise ConstraintVerificationError('replanned profile has no verifiable editable parameters')
    # Export/serialization is a separate boundary from a successful recompute.
    with tempfile.TemporaryDirectory(prefix='profile-reopen-') as folder:
        saved = Path(folder) / 'saved.FCStd'
        reopened = Path(folder) / 'reopened.FCStd'
        document.saveAs(str(saved))
        shutil.copyfile(saved, reopened)
        probe = App.openDocument(str(reopened))
        try:
            probe.recompute()
            validate_document(probe, op_id='profile-reopen', action='profile.verify')
            validate_sketch(probe.getObject(name), specification, nominal=True)
            validate_profile(probe.getObject(name), closed=contract['closed_profile'])
            if _bodies(probe) != _bodies(document):
                raise ConstraintVerificationError('reopening changed downstream solid connectivity')
        finally:
            App.closeDocument(probe.Name)
    return {**result, 'schema_version': 'profile-replan-validation.v1',
            'contract_hash': digest(contract), 'sketch': name, 'saved_reopened': True}
