"""Independent design inputs and FreeCAD tool proposals for two assembly workflows."""
from app.agent.planner import Planner
from tests.test_freecad_agent_tools import ProviderTurns, call


def _rectangle(y, z, width, height):
    return dict(kind='rectangle', corner=dict(x=y, y=z), width_mm=width, height_mm=height)


def _bore(y, z):
    return dict(kind='circle', center=dict(x=y, y=z), radius_mm=3)


def _section(body, name, x, profiles, depth, *, pocket=False):
    # Sketch axes are world Y and Z. Pads extend along +X, cuts along -X.
    frame = dict(origin=dict(x=x, y=0, z=0), normal=[1, 0, 0], x_axis=[0, 1, 0])
    key = name.lower()
    yield dict(op_id=key, action='sketch.create', args=dict(name=name, body=body, frame=frame))
    for i, profile in enumerate(profiles):
        yield dict(op_id=f'{key}-{i}', action='sketch.add_profile', args=dict(sketch=name, geometry=profile))
    yield dict(op_id=key+'-feature', action='feature.pocket' if pocket else 'feature.pad',
               args=dict(name=name+'Feature', profile=name, length_mm=depth))


def _export(operations, bodies):
    return dict(operations=[*operations, dict(op_id='deliver', action='document.export',
                args=dict(objects=bodies, formats=['fcstd', 'step', 'stl']))])


def manifold(*, crossover):
    """The optional transverse slot joins the two ducts only at the second joint."""
    ops = []
    blocks = [('Inlet', 0, 22), ('Spool', 22, 34), ('Outlet', 34, 56)]
    for body, start, end in blocks:
        ops.extend(_section(body, body+'Blank', start, [_rectangle(0, 0, 32, 16)], end-start))
        ops.extend(_section(body, body+'Ducts', end, [_bore(8, 8), _bore(24, 8)], end-start, pocket=True))
    if crossover:
        ops.extend(_section('Spool', 'CrossFeed', 34, [_rectangle(8, 7, 16, 2)], 2, pocket=True))
    return _export(ops, [body for body, _, _ in blocks])


def drill_jig(*, window_offset):
    """The drill plate stays fixed. Only the middle opening on the stop moves."""
    windows = [_rectangle(y, 17, 10, 10) for y in (7, 31+window_offset, 55)]
    return _export([
        *_section('Foot', 'FootBlank', 0, [_rectangle(0, -6, 72, 6)], 16),
        *_section('Upright', 'PlateBlank', 0, [_rectangle(0, 0, 72, 40)], 12),
        *_section('Upright', 'Drill', 12, [_bore(y, 22) for y in (12, 36, 60)], 12, pocket=True),
        *_section('Stop', 'StopBlank', 12, [_rectangle(0, 10, 72, 24)], 4),
        *_section('Stop', 'Windows', 16, windows, 4, pocket=True),
    ], ['Foot', 'Upright', 'Stop'])


def _measure(kind, value, unit='count', **scope):
    return dict(kind=kind, scope=scope, comparison=dict(op='eq', value=value, unit=unit))


def _inspection(objective, features, explanation):
    active, obligations = [], []
    for key, part, condition, values, measurements in features:
        ref = dict(id=key, source_id='t1', quote=condition, condition=condition)
        active.append(dict(**ref, part_id=part, feature_id=key, values_mm=values))
        evidence = 'solid_count' if measurements[0]['kind'] == 'solid_count' else 'geometry'
        obligations.append(dict(**ref, evidence=evidence, measurements=measurements))
    planner = Planner()
    planner._client = ProviderTurns(
        [call('submit_inspection', dict(obligations=obligations))],
        [call('submit_design', dict(description=objective, part_type='assembly', active=active))],
        [call('review_design', dict(coverage={row['id']: [row['id']] for row in active},
                                    decision='agree', explanation=explanation))])
    return objective, planner


def manifold_inspection():
    # Both channels open to ambient air. Bound the test inside the flanges so
    # a path via the exterior cannot be mistaken for an internal crossover.
    def connected(a, b, expected):
        return _measure('void_connected', expected, region_min_mm=[3, 1, 1],
                        region_max_mm=[53, 31, 15], centers_mm=[a, b])

    return _inspection('做一个三段式双路分流阀。两路流道均须沿 X 方向从入口贯通到出口，阀体内部两路不能串通。', [
        ('blocks', 'valve', '三段式双路分流阀', {}, [_measure('solid_count', 3)]),
        ('flow', 'valve', '两路流道均须沿 X 方向从入口贯通到出口', {},
         [connected([5, 8, 8], [51, 8, 8], 1), connected([5, 24, 8], [51, 24, 8], 1)]),
        ('isolation', 'valve', '阀体内部两路不能串通', {}, [connected([5, 8, 8], [51, 24, 8], 0)]),
    ], '两路各自贯通仍可能在接合处串流，另用跨流道探针检查内部隔离。')


def jig_inspection():
    # The aperture plate is outside the shaft midpoint region and must still
    # be considered for the installed through check.
    region = dict(axis=[1, 0, 0], region_min_mm=[5, 5, 16], region_max_mm=[7, 67, 28])
    return _inspection('钻孔夹具由底座、立板和挡板三个实体组成。立板有三个沿 X 的直径 6 mm 通孔，'
                       '孔心 Y 坐标为 12、36、60 mm，高度 Z 均为 22 mm。装上挡板后三个孔口仍须完全开放。', [
        ('parts', 'jig', '底座、立板和挡板三个实体', {}, [_measure('solid_count', 3)]),
        ('drills', 'upright', '立板有三个沿 X 的直径 6 mm 通孔', dict(diameter=6),
         [_measure('hole_count', 3, **region), _measure('hole_diameter', 6, 'mm', **region),
          _measure('hole_through', 1, axis=[1, 0, 0],
                   component_region=dict(min_mm=[1, 1, 1], max_mm=[2, 2, 2]))]),
        ('pattern', 'upright', '孔心 Y 坐标为 12、36、60 mm，高度 Z 均为 22 mm',
         dict(y1=12, y2=36, y3=60, z=22),
         [_measure('hole_position', 0, 'mm', centers_mm=[[6, 12, 22], [6, 36, 22], [6, 60, 22]], **region)]),
        ('installed', 'jig', '装上挡板后三个孔口仍须完全开放', {}, [_measure('hole_through', 1, **region)]),
    ], '立板自身的三孔可以全部合格，但挡板开窗偏移会遮住出口。装配后另测每个孔口。')
