"""Bounded, deterministic source binding before a new acceptance contract freezes.

The parser recognizes explicit engineering assertions, not arbitrary prose. It
returns unsupported quantities instead of treating number occurrence as coverage.
No model-supplied source kind, tolerance or coordinate frame is authoritative.
"""
from __future__ import annotations

from decimal import Decimal
from itertools import product
import re
import math

from app.execution.canonical import canonical_sha256
from app.validation.quantities import NUMBER as _NUMBER, CHINESE_INTEGER, number
from app.validation.verification_intent import bind_verification_intent, non_geometric_clauses
from app.contracts.acceptance_v2 import RequirementBindingError, SourceContextV1, SourceRequirementUnavailable
from app.validation.source_obligations import (
    RELATION as _RELATION, LOWER as _LOWER, STRICT as _STRICT,
    COUNT_WORDS as _COUNT_WORDS, COUNT_VALUE, CENTERED as _CENTERED,
    inventory, normalize_relation, resolve_inventory, bind_component_scopes, inventory_hole_populations,
    CUBE, source_owners, incompatible_constraints, is_shape_transition as is_shape_transition,
)


_METRIC_UNIT = r'(?:(?:millimeters?|centimeters?|meters?|[mc]?m(?:³|3|\^3)?)(?![a-zA-Z])|立方毫米|立方厘米|立方米|毫米|厘米|米)'
_DESIGN_UNIT = r'(?:(?:source(?:\s+design)?|design|drawing)\s+)?units?\b'
_UNIT = rf'(?:{_METRIC_UNIT}|{_DESIGN_UNIT})'
_UNIT_DEFINITION = re.compile(
    rf'(?:^|(?<=[。.;\n:：]))[ \t]*(?P<count>-?{_NUMBER})[ \t]+{_DESIGN_UNIT}'
    rf'[ \t]*(?:=|equals)[ \t]*(?:exactly[ \t]+)?(?P<value>-?{_NUMBER})[ \t]*'
    rf'(?P<unit>{_METRIC_UNIT})[ \t]*(?=[。.;\n]|$)', re.I)
_DECLARED_UNIT = re.compile(rf'(?:单位|\bunits?)(?:\s*[:：=]\s*|\s+)(?P<unit>{_UNIT})(?![a-zA-Z])', re.I)
_COORDINATE_BOX = re.compile(
    r'(?P<label>[\w\u4e00-\u9fff]+?)坐标范围(?:为|[:：])?\s*' +
    r'\s*[、,，;；]?\s*'.join(
        rf'{axis}\s*[=：:]\s*(?P<{axis}lo>-?{_NUMBER})\s*(?:至|到|to)\s*'
        rf'(?P<{axis}hi>-?{_NUMBER})\s*(?P<{axis}unit>{_UNIT})?'
        for axis in 'XYZ'), re.I)
_PROPERTIES = {
    '轴心距底座安装面': ('motor_axis_height', 'motor_axis_height'),
    '轴心距底部安装面': ('motor_axis_height', 'motor_axis_height'),
    '电机轴心高度': ('motor_axis_height', 'motor_axis_height'),
    '轴心高度': ('motor_axis_height', 'motor_axis_height'),
    '方口内宽': ('square_mouth_width', 'square_mouth_width'),
    '方口内边长': ('square_mouth_width', 'square_mouth_width'),
    '夹口': ('gap', 'planar_gap'), '开口': ('gap', 'planar_gap'), '间隙': ('gap', 'planar_gap'),
    'gap': ('gap', 'planar_gap'), 'opening': ('gap', 'planar_gap'),
    '壁厚': ('wall_thickness', 'wall_thickness'), '壁的厚度': ('wall_thickness', 'wall_thickness'),
    'wall thickness': ('wall_thickness', 'wall_thickness'),
    **{name: ('side_wall_thickness', 'wall_thickness') for name in
       ('外壁厚度', '外壁的厚度', '外壁厚', '侧壁厚度', '侧壁的厚度', '侧壁厚', 'side wall thickness', 'sidewall thickness')},
    **{name: ('cavity_floor_thickness', 'wall_thickness') for name in
       ('盒体底板厚度', '盒体底面的厚度', '盒体底板厚', '盒体底厚', '盒底厚度', '盒底厚', 'cavity floor thickness')},
    '孔径': ('hole_diameter', 'hole_diameter'), '孔直径': ('hole_diameter', 'hole_diameter'),
    'hole diameter': ('hole_diameter', 'hole_diameter'), 'bore diameter': ('hole_diameter', 'hole_diameter'),
    '孔深': ('hole_depth', 'hole_depth'), 'hole depth': ('hole_depth', 'hole_depth'),
    '体积': ('volume', 'volume'), 'volume': ('volume', 'volume'),
    **{name: ('cube_edge', 'cube_edge') for name in ('边长', '棱长', 'edge length', 'side length')},
    '长度': ('length', 'overall_dimension'), '长': ('length', 'overall_dimension'), 'length': ('length', 'overall_dimension'),
    '宽度': ('width', 'overall_dimension'), '宽': ('width', 'overall_dimension'), 'width': ('width', 'overall_dimension'),
    '高度': ('height', 'overall_dimension'), '高': ('height', 'overall_dimension'), 'height': ('height', 'overall_dimension'),
    '厚度': ('thickness', 'overall_dimension'), '厚': ('thickness', 'overall_dimension'), 'thickness': ('thickness', 'overall_dimension'),
}
_PROPERTY = '|'.join(re.escape(p) for p in sorted(_PROPERTIES, key=len, reverse=True))
_DIMENSION_QUANTITY = (
    rf'(?P<value>{_NUMBER})[ \t]*(?P<unit1>{_UNIT})?[ \t]*'
    rf'(?:(?P<range>至|到|[~～–—-]|to)[ \t]*(?P<upper>{_NUMBER})[ \t]*(?P<unit2>{_UNIT})?)?[ \t]*'
    rf'(?:(?:±|\+/-)[ \t]*(?P<symmetric>{_NUMBER})|\+[ \t]*(?P<plus>{_NUMBER})[ \t]*/[ \t]*[-−][ \t]*(?P<minus>{_NUMBER}))?[ \t]*'
    rf'(?P<unit3>{_UNIT})?(?P<suffix>以上|以下)?\s*')
_SCALAR = re.compile(
    rf'(?P<prefix>{_RELATION})?\s*(?P<property>{_PROPERTY})\s*(?:改为|修改为|设为|调整为|保持为?|为|是|[:：=]|of|is|to)?\s*'
    rf'(?P<relation>{_RELATION})?\s*{_DIMENSION_QUANTITY}', re.I)
# Compose noun phrases once so a circular qualifier cannot retain a diameter
# while silently dropping the count or the passage predicate. Source obligation
# discovery is deliberately broader and independent (source_obligations.py).
_HOLE_ZH = r'(?:圆形|圆)?孔'
_HOLE_EN = r'(?:(?:circular|round)[ \t]+)?holes?\b'
_PASSAGE_ZH = r'(?:贯穿|穿透|(?:两端|双端|两头)(?:均|都)?开口)(?:的)?'
_PASSAGE_EN = r'(?:through|thru)[ -]?'
_NEGATED = re.compile(r'不(?:要|能|得|许|做|加|开|设|允许|需要)|无需|禁止|取消|避免|\b(?:without|no|not|avoid)\b', re.I)


_BREAK = re.compile(r'[，,](?![^()（）]*[)）])|[。；;\n]|\.(?!\d)|但|而是|\bbut\b', re.I)


def _negated(text, start):
    return bool(_NEGATED.search(_BREAK.split(text[:start])[-1]))


_THROUGH_HOLE = re.compile(rf'通孔|{_PASSAGE_ZH}{_HOLE_ZH}|\b{_PASSAGE_EN}{_HOLE_EN}', re.I)
# A predicative sentence is a complete assertion, not an adjective hit. Never
# lower a substring of an unknown path, target, negation, or conditional clause.
_HOLE_PASSAGE_CLAUSE = re.compile(
    rf'{_HOLE_ZH}[ \t]*(?:(?:必须|务必|需要|应当|应该|须|需|要|应)[ \t]*)?'
    r'(?:(?:为|是)[ \t]*通孔|(?:打通|打穿|贯通|贯穿|穿透|穿过)'
    r'(?P<plate>[ \t]*(?:整块板|板厚))?)')
_HOLE_CLASS_ZH = r'(?:螺钉|安装|固定|线缆|接头)'
_COUNT = re.compile(rf'(?P<relation>{_RELATION})?[ \t]*(?<![a-zA-Z0-9_.零〇一二两三四五六七八九十百千万亿点])(?P<count>{COUNT_VALUE})'
    rf'[ \t]*(?:(?:个|处|M\d+(?:\.\d+)?|圆形|圆|{_HOLE_CLASS_ZH}|independent|separate|connected|centered|(?:through|thru)[- ]?|circular|round|独立|连通|居中|贯穿|穿透|(?:两端|双端|两头)(?:均|都)?开口|通|的)[ \t]*)*'
    r'(?P<kind>实体|孔|solids?\b|holes?\b)', re.I)
_LABELLED_COUNT = re.compile(rf'(?P<kind>孔|实体)(?:的)?(?:数量|数目|数)[ \t]*(?:为|[:：=])?[ \t]*'
    rf'(?P<relation>{_RELATION})?[ \t]*(?P<count>{COUNT_VALUE})[ \t]*(?:个|处)?', re.I)
_EXPLICIT_QUANTITY = re.compile(rf'(?<![a-zA-Z0-9_.]){_NUMBER}\s*{_UNIT}(?![a-zA-Z])', re.I)
_OTHER_ENGINEERING_QUANTITY = re.compile(
    rf'(?<![a-zA-Z0-9_.]){_NUMBER}\s*(?:°|度|弧度|deg(?:rees?)?\b|rad(?:ians?)?\b|英寸|inches?\b)|'
    rf'(?:{_NUMBER}|[一二两三四五六七八九十]+)[ \t]*(?:个|处|颗|条|只)[ \t]*'
    r'(?:支脚|支柱|支撑|槽|孔|实体|齿|筋|凸台|通道|倒角|圆角)|'
    rf'\b(?:{_NUMBER}|one|two|three|four|five|six)[ \t]+(?:(?!(?:mm|cm|m|units?|source|design|drawing)\b)[a-z-]+[ \t]+){{0,2}}'
    r'(?:legs?|supports?|ribs?|fins?|pins?|posts?|slots?|teeth|holes?|solids?)\b', re.I)
_BOX_DIMENSIONS = re.compile(rf'(?P<x>{_NUMBER})\s*[x×*]\s*(?P<y>{_NUMBER})\s*[x×*]\s*(?P<z>{_NUMBER})\s*(?P<unit>{_UNIT})?', re.I)
_DIAMETER = re.compile(rf'(?P<prefix>{_RELATION})?\s*(?:直径|diameter)\s*(?:改为|修改为|设为|调整为|保持为?|为|是|of|is|to|[:：=])?\s*'
    rf'(?P<relation>{_RELATION})?\s*{_DIMENSION_QUANTITY}', re.I)
_RADIUS = re.compile(rf'(?P<prefix>{_RELATION})?[ \t]*(?:半径|radius)[ \t]*(?:改为|修改为|设为|调整为|保持为?|为|是|of|is|to|[:：=])?[ \t]*'
    rf'(?P<relation>{_RELATION})?[ \t]*{_DIMENSION_QUANTITY}', re.I)
_PRIMITIVE = re.compile(r'圆柱(?:体)?|\bcylinder\b|球(?:体)?|\bsphere\b', re.I)
_NOMINAL_CUBE = re.compile(rf'(?P<prefix>{_RELATION})?\s*{_DIMENSION_QUANTITY}(?:的\s*)?(?:{CUBE.pattern})', re.I)


def _single_cube_subject(text):
    return {m['kind'] for m in source_owners(text)} == {'cube'}


def _cube_conflicts(requirements, unsupported):
    scopes = {}
    for row in requirements:
        if row['kind'] == 'cube_edge':
            scopes.setdefault(canonical_sha256(row['scope']), []).append(row)
    for rows in scopes.values():
        conflicting = incompatible_constraints(rows, ('cube_edge',))
        unsupported.extend({'source_input_id': r['source_input_id'], 'source_span': r['source_span'],
                            'reason': 'primitive_dimension_conflict'} for r in rows
                           if r['requirement_id'] in conflicting)


def _primitive_subject(text, start, end, primitive_context=None):
    """Resolve a named material primitive, never a hole or another feature."""
    # Quantity source spans retain legacy trailing whitespace for stable IDs.
    # That whitespace must not move ownership across a newline into a hole.
    end = start + len(text[start:end].rstrip())
    start += len(text[start:end]) - len(text[start:end].lstrip())
    lo = max(text.rfind(c, 0, start) for c in ',，;；。\n') + 1
    hi = min([p for c in ',，;；。\n' if (p := text.find(c, end)) >= 0] or [len(text)])
    clause = text[lo:hi]
    if re.search(r'孔|圆角|槽|\b(?:hole|bore|fillet|slot)\b', clause, re.I):
        return None
    def connects(fragment):
        for pattern in (_SCALAR, _DIAMETER, _RADIUS, _SUFFIX_DIMENSION):
            fragment = pattern.sub('', fragment)
        return re.fullmatch(r'(?:\s|的|模型|几何模型|整体|其|它|of\b|with\b|and\b|the\b|model\b|solid\b)*', fragment, re.I)
    matches = [m for m in _PRIMITIVE.finditer(clause)
               if (m.end()+lo <= start and connects(text[m.end()+lo:start]))
               or (m.start()+lo >= end and connects(text[end:m.start()+lo]))]
    if not matches and connects(text[lo:start]) and not re.search(r'孔|板|盒|盖|支脚|安装耳|\b(?:hole|plate|box|lid|foot)\b', text, re.I):
        matches = list(_PRIMITIVE.finditer(text))
    kinds = {'cylinder' if re.search(r'圆柱|cylinder', m.group(), re.I) else 'sphere' for m in matches}
    if (not kinds and primitive_context and primitive_context['kind'] in {'cylinder', 'sphere'}
            and not source_owners(text) and connects(text[lo:start]) and connects(text[end:hi])):
        return primitive_context['kind']
    return next(iter(kinds)) if len(kinds) == 1 else None
_HOLE_SIZE = re.compile(rf'(?P<relation>{_RELATION})?\s*{_DIMENSION_QUANTITY}'
    rf'\s+(?:diameter\s+)?(?:{_PASSAGE_EN})?{_HOLE_EN}', re.I)
_SIZED_HOLE_COUNT = re.compile(rf'(?P<relation>{_RELATION})?\s*\b(?P<count>one|two|three|four|five|six|single|an?|\d+)\s+'
    rf'(?:centered\s+|central\s+)?{_NUMBER}\s*{_UNIT}\s+(?:diameter\s+)?(?:{_PASSAGE_EN})?{_HOLE_EN}', re.I)
_CHINESE_SIZED_HOLE_COUNT = re.compile(
    rf'(?P<relation>{_RELATION})?\s*(?<![a-zA-Z0-9_.零〇一二两三四五六七八九十百千万亿点])(?P<count>{COUNT_VALUE})\s*[个处]\s*'
    rf'(?:孔径|直径)\s*(?:为|[:：=])?\s*(?:{_RELATION})?\s*{_NUMBER}\s*(?:{_UNIT})?\s*(?:以上|以下)?\s*的?\s*(?:{_PASSAGE_ZH}|通|盲)?{_HOLE_ZH}', re.I)
_SUFFIX_DIMENSION = re.compile(rf'(?P<relation>{_RELATION})?\s*(?P<value>{_NUMBER})\s*(?P<unit>{_UNIT})?\s*'
    rf'(?P<property>long\b|wide\b|thick\b|high\b|[长宽厚高](?!度|\s*{_NUMBER}))', re.I)
_WORLD_AXIS = re.compile(r'(?:世界|world)\s*(?P<axis>[xyz])\s*(?:轴|axis)?', re.I)
_LOCAL_AXIS = re.compile(r'(?:局部|local)\s*(?P<axis>[xyz])\s*(?:轴|axis)?', re.I)
_PRESERVED_PROPERTY = _PROPERTY + r'|直径|半径|diameter|radius'
_PRESERVATION = re.compile(
    rf'(?:(?:保持|保留)\s*(?P<leading>{_PRESERVED_PROPERTY})(?:\s*(?:不变|原值))?|'
    rf'(?P<trailing>{_PRESERVED_PROPERTY})\s*(?:保持)?(?:不变|原值)|'
    rf'(?:preserve|keep)\s+(?:the\s+)?(?P<english>{_PRESERVED_PROPERTY})(?:\s+(?:unchanged|the same))?)', re.I)
_DESIGN_REQUEST = re.compile(
    r'(?:^|(?<=[，,。.!！?？；;\n]))\s*(?:(?:我想\s*)?(?:(?:请|帮我|请帮我|给我|麻烦)\s*)?'
    r'(?:设计|创建|构建|制作|生成|打印|做)\s*(?P<zh>一\s*个|1\s*个)|'
    r'(?:please\s+)?(?:design|create|build|make|generate)\s+(?P<en>a|an|one)\b)', re.I)
_DESIGN_PRODUCT = re.compile(r'板|盒|长方体|正方形|正方体|方块|立方体|圆柱(?:体)?|球(?:体)?|挂钩|外壳|夹具|支架|花器|花瓶|零件|模型|装配体|组件|'
    r'\b(?:plate|box|block|square|cube|rectangle|cylinder|sphere|hook|enclosure|bracket|part|model|assembly)\b', re.I)
_EQUAL_AXIS_SOLID = re.compile(r'正方体|立方体|\bcube\b', re.I)
_CLAMP_PLATE = re.compile(
    rf'(?:可?(?:夹在|夹住|夹到)|\bclamps?\s+(?:to|onto|on)\s+(?:an?\s+)?)\s*'
    rf'(?:(?:厚度|板厚|厚)\s*(?:为|是|[:：=])?\s*)?(?P<relation>{_RELATION})?\s*{_DIMENSION_QUANTITY}'
    r'\s*(?:厚的?|的|thick\s+)?\s*(?:桌板|台面板|desktop\b|tabletop\b|table\s+top\b)', re.I)
_EXTERNAL_PLATE_CLAUSE = re.compile(
    r'(?:可?(?:夹在|夹住|夹到)|用于|适配|\bfor\b|\bclamps?\b)[^，,。；;\n]*'
    r'(?:桌板|台面板|desktop\b|tabletop\b|table\s+top\b)[^，,。；;\n]*', re.I)


def _preceding_hole_subject(text, start, end):
    """Resolve only an adjacent, complete hole noun phrase, never a product.

    A comma/newline does not change "through circular hole, diameter 6mm".
    An intervening owner, modifier or ambiguous multi-object clause does. Keep
    original offsets so the inherited subject remains auditable independently
    of the dimension's own source quote.
    """
    start += len(text[start:end]) - len(text[start:end].lstrip())
    lo = max(text.rfind(c, 0, start) for c in ',，;；。\n') + 1
    if not lo or text[lo:start].strip():
        return None
    before = text[:lo-1]
    previous_start = max(before.rfind(c) for c in ',，;；。\n') + 1
    phrase = before[previous_start:].strip()
    counted = _COUNT.fullmatch(phrase)
    if (not _THROUGH_HOLE.fullmatch(phrase) and not re.fullmatch(_HOLE_ZH, phrase)
            and not re.fullmatch(_HOLE_EN, phrase, re.I)
            and not (counted and counted['kind'].lower().startswith(('孔', 'hole')))):
        return None
    a = previous_start + len(before[previous_start:]) - len(before[previous_start:].lstrip())
    return [a, a + len(phrase)]


def _quantity(value, unit, unit_scale=None):
    if re.fullmatch(_DESIGN_UNIT, unit, re.I):
        return float(number(value) * unit_scale), 'mm'
    normalized = unit.lower().replace('^', '').replace('³', '3')
    normalized = {'millimeter': 'mm', 'centimeter': 'cm', 'meter': 'm'}.get(normalized.rstrip('s'), normalized)
    cubic = '3' in normalized or normalized.startswith('立方')
    base = normalized.replace('3', '').replace('立方', '')
    factor = {'mm': 1, '毫米': 1, 'cm': 10, '厘米': 10, 'm': 1000, '米': 1000}[base]
    return float(number(value) * Decimal(factor) ** (3 if cubic else 1)), 'mm3' if cubic else 'mm'


def _design_units(sources):
    """Collect shared unit authority before context clauses are masked."""
    definitions, scales, declarations = [], [], []
    for source in sources:
        declared = [(m.span(), m['unit']) for m in _DECLARED_UNIT.finditer(source['text'])]
        declared.extend((row['source_span'], row['declared_unit']) for row in non_geometric_clauses(source['text'])
                        if 'declared_unit' in row)
        for (start, end), unit in declared:
            declarations.append({'unit': unit, 'source_input_id': source['source_input_id'],
                                 'source_span': [start, end], 'source_quote': source['text'][start:end]})
        for match in _UNIT_DEFINITION.finditer(source['text']):
            try:
                value, unit = _quantity(match['value'], match['unit'])
                count = number(match['count'])
                scale = Decimal(str(value)) / count if count > 0 and math.isfinite(value) and value > 0 and unit == 'mm' else None
            except ValueError:
                scale = None  # Preserve an invalid definition as a sourced diagnostic.
            definitions.append({'source_input_id': source['source_input_id'],
                                'source_span': list(match.span()), 'source_quote': match.group()})
            scales.append(scale)
    valid = bool(scales) and None not in scales and len(set(scales)) == 1
    scale = scales[0] if valid else None
    conversions = {(_quantity(1, row['unit'], scale) if scale is not None or
                    not re.fullmatch(_DESIGN_UNIT, row['unit'], re.I) else None) for row in declarations}
    valid_declarations = len(conversions) == 1 and None not in conversions
    return {'scale': scale, 'definitions': definitions, 'declarations': declarations,
            'declared_unit': declarations[0]['unit'] if valid_declarations else None}


def extract_requirements(objective: str, *, source_input_id: str = 'objective', source_kind: str = 'user',
                         verified_state=None, execution_scope='cad_geometry', plate_context=None, primitive_context=None,
                         unit_context=None) -> dict:
    requirements, unsupported, covered = [], [], []
    source_text = objective
    unit_context = unit_context or _design_units([{'source_input_id': source_input_id, 'text': objective}])
    context_spans = [item['source_span'] for item in non_geometric_clauses(objective)]
    definitions = [row for row in unit_context['definitions'] if row['source_input_id'] == source_input_id]
    if unit_context['declarations'] and unit_context['declared_unit'] is None:
        unsupported.extend({'source_span': row['source_span'], 'reason': 'unit_declaration_conflict_or_unbound'}
                           for row in unit_context['declarations'] if row['source_input_id'] == source_input_id)
    if unit_context['scale'] is not None:
        context_spans.extend(row['source_span'] for row in definitions)
    else:
        unsupported.extend({'source_span': row['source_span'], 'reason': 'unit_definition_invalid'} for row in definitions)
    # Mask complete context clauses at their original offsets. Never strip
    # keywords out of mixed assertions, nor rewrite a saved source quote.
    for start, end in context_spans:
        objective = objective[:start] + ' ' * (end - start) + objective[end:]
    obligations = inventory(objective, source_input_id=source_input_id)
    if unit_context['scale'] is None:
        metric_declarations = [m.span() for m in _DECLARED_UNIT.finditer(objective)
                               if not re.fullmatch(_DESIGN_UNIT, m['unit'], re.I)]
        unsupported.extend({'source_span': list(match.span()), 'reason': 'quantity_unit_unbound'}
                           for match in re.finditer(rf'(?<![a-zA-Z]){_DESIGN_UNIT}', objective, re.I)
                           if not any(a <= match.start() and match.end() <= b for a, b in metric_declarations))
    # Validate whole Chinese tokens before any shorter pattern can consume a
    # suffix of an ambiguous number. Original quotes/offsets remain untouched.
    numeric_spans = [m.span() for pattern in (_EXPLICIT_QUANTITY, _SCALAR, _BOX_DIMENSIONS,
                    _COORDINATE_BOX, _COUNT, _LABELLED_COUNT) for m in pattern.finditer(objective)]
    for token in re.finditer(rf'{CHINESE_INTEGER}(?:点[零〇一二两三四五六七八九]+)?', objective):
        if not any(a <= token.start() and token.end() <= b for a, b in numeric_spans):
            continue
        try:
            number(token.group())
        except ValueError:
            unsupported.append({'source_span': list(token.span()), 'reason': 'quantity_number_ambiguous'})
    if unsupported:
        return {'schema_version': 'requirement-extraction.v1', 'requirements': [],
                'unsupported': unsupported, 'obligations': obligations}
    comparison_spans = []
    declarations = list(_DECLARED_UNIT.finditer(objective))
    declared_unit = unit_context['declared_unit']
    design_requests, external_references, external_spans = [], [], []
    design_request = _DESIGN_REQUEST.search(objective)

    def reference(start, end, label):
        return {'reference_id': f's-{source_input_id}-{start}-{end}-{label}',
                'source_input_id': source_input_id, 'source_kind': source_kind,
                'source_span': [start, end], 'source_quote': source_text[start:end]}

    def append(start, end, prop, kind, comparison, scope=None, *, identity=None, inherits_unit=False):
        identity = identity or f'r-{source_input_id}-{start}-{end}-{prop}'
        if comparison.get('tolerance_minus') or comparison.get('tolerance_plus'):
            comparison['tolerance_source_refs'] = [identity + '-tolerance']
        requirements.append({'requirement_id': identity, 'source_input_id': source_input_id,
            'source_kind': source_kind, 'source_span': [start, end], 'source_quote': source_text[start:end],
            'property': prop, 'kind': kind, 'comparison': comparison, 'scope': scope or {},
            'tolerance_source_refs': comparison.get('tolerance_source_refs', [])})
        if kind.startswith(('cylinder_', 'sphere_')) and primitive_context and not source_owners(objective):
            requirements[-1]['derivation'] = {'rule': 'saved_primitive_subject.v1',
                                             'subject_sources': primitive_context['subjects']}
        inherited = declared_unit and (inherits_unit or not _EXPLICIT_QUANTITY.search(objective[start:end])) and comparison['unit'] != 'count'
        unit_sources = []
        if inherited:
            if declarations:
                requirements[-1]['unit_source_span'] = list(declarations[0].span())
            unit_sources.extend({k: v for k, v in row.items() if k != 'unit'} for row in unit_context['declarations'])
        if (re.search(_DESIGN_UNIT, objective[start:end], re.I) or
                inherited and re.fullmatch(_DESIGN_UNIT, declared_unit, re.I)) and comparison['unit'] == 'mm':
            unit_sources.extend(unit_context['definitions'])
        if unit_sources:
            requirements[-1]['unit_sources'] = unit_sources
        covered.append((start, end))

    def quantity(value, unit):
        return _quantity(value, unit, unit_context['scale'])

    def relation_comparison(match, value, unit):
        # Every word order goes through the same boundary policy. In
        # particular, a diameter shortcut cannot turn a rejected > into =.
        groups = match.groupdict()
        keys = [key for key in ('prefix', 'relation', 'suffix') if groups.get(key)]
        relations = [normalize_relation(groups[key]) for key in keys]
        reason = ('multiple_comparison_relations' if len(relations) > 1 else
                  'strict_boundary_unsupported' if any(r in _STRICT for r in relations) else None)
        if reason:
            unsupported.append({'source_span': list(match.span()), 'reason': reason})
            covered.append(match.span())
            return None
        relation = next(iter(relations), '')
        comparison_spans.extend(match.span(key) for key in keys)
        op = 'ge' if relation in _LOWER else 'le' if relation else 'eq'
        return {'op': op, {'eq': 'value', 'ge': 'lower', 'le': 'upper'}[op]: value, 'unit': unit}

    def dimension_comparison(match):
        unit = match['unit1'] or match['unit2'] or match['unit3'] or declared_unit
        if unit is None:
            unsupported.append({'source_span': list(match.span()), 'reason': 'quantity_unit_unbound'})
            return None
        value, canonical_unit = quantity(match['value'], unit)
        comparison = relation_comparison(match, value, canonical_unit)
        if comparison is None:
            return None
        if match['range']:
            upper, upper_unit = quantity(match['upper'], match['unit2'] or match['unit3'] or unit)
            if comparison['op'] != 'eq' or upper_unit != canonical_unit or upper < value:
                unsupported.append({'source_span': list(match.span()), 'reason': 'range_relation_conflict'})
                return None
            comparison = {'op': 'range', 'lower': value, 'upper': upper, 'unit': canonical_unit}
        if match['symmetric'] or match['plus']:
            if comparison['op'] != 'eq':
                unsupported.append({'source_span': list(match.span()), 'reason': 'range_tolerance_conflict'})
                return None
            minus, _ = quantity(match['symmetric'] or match['minus'], match['unit3'] or unit)
            plus, _ = quantity(match['symmetric'] or match['plus'], match['unit3'] or unit)
            comparison.update(tolerance_minus=minus, tolerance_plus=plus)
        return comparison

    shape_transition = is_shape_transition(objective)
    for match in CUBE.finditer(objective):
        # In a conversion request the cube names the before-state. Requiring
        # cube_shape=1 in the final acceptance would contradict the requested
        # rectangular result and tempts the planner to submit the invalid
        # cube_shape=0 workaround rejected by AcceptanceCheckV2.
        if not shape_transition:
            append(*match.span(), 'cube_shape', 'cube_shape', {'op': 'eq', 'value': 1., 'unit': 'count'})
    cube_refs = [r['requirement_id'] for r in requirements if r['kind'] == 'cube_shape']
    cube_refs = (cube_refs if _single_cube_subject(objective) else
                 (primitive_context or {}).get('cube_shape_refs', []) if not source_owners(objective) else [])

    def append_cube_edge(match, comparison):
        if not cube_refs:
            unsupported.append({'source_span': list(match.span()), 'reason': 'primitive_subject_unbound'})
            return
        append(*match.span(), 'cube_edge', 'cube_edge', comparison)
        requirements[-1]['derivation'] = {'rule': 'cube_equal_edges.v1', 'source_refs': cube_refs}

    for match in _NOMINAL_CUBE.finditer(objective):
        if comparison := dimension_comparison(match):
            append_cube_edge(match, comparison)

    # The receiving plate is an input to the design, not a component whose
    # thickness may be measured on the generated hook. A confirmed concept can
    # check necessary clearance; geometry alone never establishes clamping.
    for match in _CLAMP_PLATE.finditer(objective):
        external_spans.append(match.span())
        covered.append(match.span())
        comparison = dimension_comparison(match)
        if comparison is None:
            continue
        if execution_scope != 'concept_geometry':
            unsupported.append({'source_span': list(match.span()), 'reason': 'external_fit_confirmation_required'})
            continue
        upper = (comparison.get('value', 0) + comparison.get('tolerance_plus', 0)
                 if comparison['op'] == 'eq' else comparison.get('upper'))
        if comparison['unit'] != 'mm' or upper is None or upper <= 0:
            unsupported.append({'source_span': list(match.span()), 'reason': 'external_dimension_bound_required'})
            continue
        ref = {**reference(*match.span(), 'external-plate'), 'property': 'plate_thickness',
               'comparison': comparison}
        if comparison.get('tolerance_minus') or comparison.get('tolerance_plus'):
            comparison['tolerance_source_refs'] = [ref['reference_id'] + '-tolerance']
        external_references.append(ref)
        append(*match.span(), 'gap', 'planar_gap', {'op': 'ge', 'lower': upper, 'unit': 'mm'})
        requirements[-1]['derivation'] = {'rule': 'external_plate_clearance.v1', 'source_refs': [ref['reference_id']]}

    # Do not let a different word order fall back to an overall part dimension.
    # Unrecognized receiving-object assertions stay unverified, even when a
    # labelled thickness inside that phrase is recognizable by the scalar parser.
    for clause in _EXTERNAL_PLATE_CLAUSE.finditer(objective):
        if _EXPLICIT_QUANTITY.search(clause.group()) and not any(
                clause.start() <= a < b <= clause.end() for a, b in external_spans):
            unsupported.append({'source_span': list(clause.span()), 'reason': 'external_reference_property_unbound'})
            external_spans.append(clause.span())
            covered.append(clause.span())

    for match in _COORDINATE_BOX.finditer(objective):
        units = [match[axis+'unit'] for axis in 'XYZ' if match[axis+'unit']]
        default_unit = declared_unit or (units[0] if units and len(set(units)) == 1 else None)
        axis_units = [match[axis+'unit'] or default_unit for axis in 'XYZ']
        if None in axis_units or re.search(r'空腔|腔体|内部|cavity|void', match['label'], re.I):
            unsupported.append({'source_span':list(match.span()), 'reason':
                'quantity_unit_unbound' if None in axis_units else 'void_component_scope_unbound'})
            covered.append(match.span())
            continue
        lo = [quantity(match[axis+'lo'],unit)[0] for axis, unit in zip('XYZ', axis_units)]
        hi = [quantity(match[axis+'hi'],unit)[0] for axis, unit in zip('XYZ', axis_units)]
        if any(a >= b for a,b in zip(lo,hi)) or any(quantity(1,unit)[1] != 'mm' for unit in axis_units):
            unsupported.append({'source_span':list(match.span()),'reason':'component_bounds_invalid'})
            covered.append(match.span())
            continue
        append(*match.span(), 'component_bounds', 'bounding_box', {'op':'eq','value':0.,'unit':'mm'},
            {'frame':'world','component_region':{'min_mm':lo,'max_mm':hi}},
            inherits_unit=any(not match[axis+'unit'] for axis in 'XYZ'))
        requirements[-1]['derivation'] = {'rule':'explicit_component_bounds_residual.v1',
                                           'component_label':match['label']}

    for match in _SUFFIX_DIMENSION.finditer(objective):
        if any(a <= match.start('value') < b for a, b in external_spans):
            continue
        raw=match['property'].lower()
        prop={'long':'length','wide':'width','thick':'thickness','high':'height',
              '长':'length','宽':'width','厚':'thickness','高':'height'}[raw]
        if not (unit := match['unit'] or declared_unit):
            unsupported.append({'source_span': list(match.span()), 'reason': 'quantity_unit_unbound'})
            continue
        value,unit=quantity(match['value'],unit)
        comparison = relation_comparison(match, value, unit)
        if comparison is None:
            continue
        if cube_refs:
            append_cube_edge(match, comparison)
        elif prop == 'height' and _primitive_subject(objective, *match.span(), primitive_context) == 'cylinder':
            append(*match.span(),'cylinder_height','cylinder_height',comparison)
        else:
            append(*match.span(),prop,'overall_dimension',comparison,
                {'axis':{'length':[1,0,0],'width':[0,1,0],'height':[0,0,1],'thickness':[0,0,1]}[prop]})

    preservation_spans = []
    baseline = (verified_state or {}).get('verified_acceptance')
    for match in _PRESERVATION.finditer(objective):
        preservation_spans.append(match.span())
        raw = (match['leading'] or match['trailing'] or match['english']).lower()
        primitive = _primitive_subject(objective, *match.span(), primitive_context)
        prior_measurements = (baseline or {}).get('measurements', [])
        radial = {'直径':'diameter','diameter':'diameter','半径':'radius','radius':'radius'}.get(raw)
        if radial:
            if primitive is None:
                measured_primitives = {m['kind'].split('_')[0] for m in prior_measurements
                    if m['kind'] in {'cylinder_diameter','cylinder_radius','sphere_diameter','sphere_radius'}}
                primitive = next(iter(measured_primitives)) if len(measured_primitives) == 1 else None
            prop = kind = (primitive or 'unbound_material') + '_' + radial
        else:
            prop, kind = _PROPERTIES[raw]
            if prop == 'height' and primitive == 'cylinder':
                prop = kind = 'cylinder_height'
        scale = 1.
        candidates = [m for m in prior_measurements if m['kind'] == kind]
        if radial and primitive and not candidates:
            alternate = primitive + ('_diameter' if radial == 'radius' else '_radius')
            candidates = [m for m in prior_measurements if m['kind'] == alternate]
            scale = .5 if radial == 'radius' else 2.
        if kind == 'overall_dimension':
            axis = {'length':[1,0,0], 'width':[0,1,0], 'height':[0,0,1], 'thickness':[0,0,1]}[prop]
            candidates = [m for m in candidates if m['scope'].get('axis') == axis]
        # Repeated objective/basis assertions can produce identical sealed
        # measurements. Their duplication is not a second geometric target.
        if len(candidates) > 1 and all(m['kind'] == candidates[0]['kind'] and m['scope'] == candidates[0]['scope']
                and m['values'] == candidates[0]['values'] for m in candidates):
            candidates = candidates[:1]
        if baseline and baseline.get('revision_id') == (verified_state or {}).get('revision_id') and len(candidates) == 1:
            prior = candidates[0]
            values = prior['values']
            # Unequal holes or local probes cannot stand in for a whole-feature preservation requirement.
            scope = prior['scope']
            if (values and all(isinstance(v, (int,float)) and not isinstance(v,bool) and math.isfinite(v) and v >= 0 for v in values)
                    and max(values) - min(values) <= 1e-7 and not scope.get('region_min_mm')
                    and not scope.get('object_ref') and not scope.get('component_region') and scope.get('frame')!='selected_object'
                    and scope.get('point_mm') is None and not scope.get('centers_mm')):
                append(*match.span(), prop, kind, {'op':'eq','value':values[0]*scale, 'unit':'mm3' if kind=='volume' else 'mm'}, scope)
                requirements[-1]['derivation'] = {'rule':'sealed_independent_measurement.v1',
                    **{k:baseline[k] for k in ('revision_id','evidence_id','evidence_sha256','acceptance_digest','artifact_sha256s')},
                    'check_id': prior['check_id']}
                if scale != 1.:
                    requirements[-1]['derivation'].update(rule='sealed_material_radius_diameter.v1',
                        source_kind=prior['kind'], scale=scale)
                continue
        unsupported.append({'source_span':list(match.span()), 'reason':'preservation_baseline_required'})

    for match in _BOX_DIMENSIONS.finditer(objective):
        # A triplet is only interpreted as L/W/T for an explicitly named plate
        # or box. A product/model code is not dimensional authority.
        prefix = re.split(r'[，,。；;\n]', objective[:match.start()])[-1]
        if (not cube_refs and not re.search(r'板|长方体|盒|支脚|安装柱|凸台|密封槽|腔体|空腔|内部|plate|box|block|cavity|lid|cover|foot|boss', prefix, re.I)
                and not re.match(r'\s*(?:(?:plate|box|block)\b|的?(?:板|盒|长方体))', objective[match.end():], re.I)):
            continue
        if re.search(_RELATION, prefix, re.I):
            unsupported.append({'source_span': list(match.span()), 'reason': 'triplet_relation_unbound'})
            covered.append(match.span())
            continue
        if not (source_unit := match['unit'] or declared_unit):
            unsupported.append({'source_span': list(match.span()), 'reason': 'quantity_unit_unbound'})
            continue
        for component, prop, axis in [('x', 'length', [1, 0, 0]), ('y', 'width', [0, 1, 0]), ('z', 'thickness', [0, 0, 1])]:
            value, unit = quantity(match[component], source_unit)
            if cube_refs:
                append(*match.span(), prop, 'cube_edge', {'op': 'eq', 'value': value, 'unit': unit})
                requirements[-1]['derivation'] = {'rule': 'cube_equal_edges.v1', 'source_refs': cube_refs}
            else:
                append(*match.span(), prop, 'overall_dimension', {'op': 'eq', 'value': value, 'unit': unit}, {'axis': axis})

    for match in _SCALAR.finditer(objective):
        if any(a <= match.start('value') < b for a,b in covered):
            continue
        prop, kind = _PROPERTIES[match['property'].lower()]
        comparison = dimension_comparison(match)
        if comparison is None:
            continue
        if prop == 'thickness' and re.search(r'(?:电机|带筋|L[型形])(?:安装)?支架', objective, re.I) and match['property'] in {'厚度', '厚'} and not re.search(r'(?:总|整体|总体|包络)\s*$', objective[:match.start('property')]):
            prop = kind = 'mounting_plate_gauge'
        if kind == 'cube_edge' or cube_refs and kind == 'overall_dimension':
            append_cube_edge(match, comparison)
            continue
        scope = {}
        if prop == 'side_wall_thickness':
            scope = {'wall_mode': 'side_walls'}
        elif prop == 'cavity_floor_thickness':
            scope = {'wall_mode': 'cavity_floor'}
        elif prop == 'height' and _primitive_subject(objective, *match.span(), primitive_context) == 'cylinder':
            prop = kind = 'cylinder_height'
        if kind == 'overall_dimension':
            scope = {'axis': {'length': [1, 0, 0], 'width': [0, 1, 0],
                              'height': [0, 0, 1], 'thickness': [0, 0, 1]}[prop]}
        append(*match.span(), prop, kind, comparison, scope)
    if design_request and _EQUAL_AXIS_SOLID.search(objective[design_request.end():]):
        length_requirements = [
            row for row in requirements
            if row['kind'] == 'overall_dimension' and row['property'] == 'length'
        ]
        if len(length_requirements) == 1:
            length = length_requirements[0]
            for prop, axis in (('width', [0, 1, 0]), ('height', [0, 0, 1])):
                existing = [
                    row for row in requirements
                    if row['kind'] == 'overall_dimension' and row['property'] == prop
                ]
                if existing:
                    if any(row['comparison'] != length['comparison'] for row in existing):
                        unsupported.append({
                            'source_span': list(length['source_span']),
                            'reason': 'equal_axis_constraint_conflict',
                        })
                    continue
                append(
                    *length['source_span'],
                    prop,
                    'overall_dimension',
                    dict(length['comparison']),
                    {'axis': axis},
                    identity=length['requirement_id'] + '-' + prop,
                )
                requirements[-1]['derivation'] = {
                    'rule': 'equal_axis_solid_edge.v1',
                    'source_refs': [length['requirement_id']],
                }
    for match in re.finditer(rf'(?:底部|底座|底板)?(?:安装|固定)?孔距\s*(?:为|是|[:：=])?\s*'
                             rf'(?P<a>{_NUMBER})\s*[×x*]\s*(?P<b>{_NUMBER})\s*(?P<unit>{_METRIC_UNIT})', objective, re.I):
        # An unqualified adjacent pitch belongs to the preceding base pattern
        # only when the source names it. A motor flange has a different pitch.
        prior = re.split(r'[。；;\n]', objective[:match.start()])[-1].rstrip('，, ')
        previous_clause = re.split(r'[，,]', prior)[-1]
        if not (match.group().startswith(('底部', '底座', '底板')) or
                re.search(r'(?:底部|底座|底板)[^，。；]*孔', previous_clause)):
            continue
        values = sorted(quantity(match[key], match['unit'])[0] for key in ('a','b'))
        for prop, value in zip(('base_pitch_short', 'base_pitch_long'), values):
            append(*match.span(), prop, prop, {'op':'eq','value':value,'unit':'mm'})
    for match in re.finditer(r'(?<![不未])内腔封底', objective):
        append(*match.span(), 'sealed_cavity', 'sealed_cavity', {'op': 'eq', 'value': 1., 'unit': 'count'})
    for match in re.finditer(r'方口(?=(?:空心)?(?:花器|花瓶))', objective):
        if not any(r['kind'] == 'square_mouth_width' for r in requirements):
            append(*match.span(), 'square_mouth', 'square_mouth', {'op': 'eq', 'value': 1., 'unit': 'count'})
    for match in re.finditer(r'(?<!非)(?<!不是)(?<!无需)(?<!不要)单实体', objective):
        append(*match.span(), 'solid_count', 'solid_count', {'op': 'eq', 'value': 1., 'unit': 'count'})
    for match in [*_LABELLED_COUNT.finditer(objective), *_COUNT.finditer(objective)]:
        if re.search(r'(?:直径|半径|孔径|[ØøΦφ]|diameter|radius)\s*$', objective[:match.start('count')], re.I):
            continue
        if any(a <= match.start('count') < b for a, b in covered):
            continue  # A preceding labelled dimension is not the next line's hole count.
        raw = match['count'].lower()
        count = _COUNT_WORDS[raw] if raw in _COUNT_WORDS else int(number(raw))
        kind = 'hole_count' if match['kind'].lower().startswith(('孔', 'hole')) else 'solid_count'
        comparison = relation_comparison(match, float(count), 'count')
        if comparison is not None:
            start, end = match.span()
            base = re.search(r'(?:底部|底面)(?:需要|设有|有|设|开设|开)?\s*$', objective[:start])
            if kind == 'hole_count' and base:
                start = base.start()
                kind = 'base_mount_hole_count'
            append(start, end, kind, kind, comparison)
    for match in list(_SIZED_HOLE_COUNT.finditer(objective)) + list(_CHINESE_SIZED_HOLE_COUNT.finditer(objective)):
        if any(r['kind'] == 'hole_count' and r['source_span'][0] <= match.start('count') < r['source_span'][1]
               for r in requirements):
            continue
        raw=match['count'].lower()
        comparison = relation_comparison(match, float(_COUNT_WORDS[raw] if raw in _COUNT_WORDS else number(raw)), 'count')
        if comparison is not None:
            append(*match.span(), 'hole_count', 'hole_count', comparison)
    for match in list(_DIAMETER.finditer(objective)) + list(_HOLE_SIZE.finditer(objective)):
        # The same quantity can match several word-order patterns. Once bound
        # or rejected, it must not be reinterpreted by a shorter fallback.
        if any(r['source_span'][0] <= match.start('value') < r['source_span'][1]
               for r in requirements + unsupported
               if r.get('property') == 'hole_diameter' or 'reason' in r):
            covered.append(match.span())
            continue
        # Source IDs retain legacy whitespace, but ownership must not cross a
        # line simply because a quantity regex consumed its leading whitespace.
        start = match.start() + len(match.group()) - len(match.group().lstrip())
        end = match.start() + len(match.group().rstrip())
        lo = max(objective.rfind(c, 0, start) for c in ',，;；。\n') + 1
        hi = min([p for c in ',，;；。\n' if (p := objective.find(c, end)) >= 0] or [len(objective)])
        clause = objective[lo:hi]
        if re.match(r'\s*的?\s*(?:分度圆|节圆|bolt circle|pitch circle)', objective[end:], re.I):
            continue
        primitive = _primitive_subject(objective, *match.span(), primitive_context)
        inherited_subject = None
        if not primitive and not re.search(r'孔|hole|bore', clause, re.I):
            inherited_subject = _preceding_hole_subject(objective, *match.span())
            if inherited_subject is None:
                continue
        comparison = dimension_comparison(match)
        if comparison is not None:
            kind = primitive + '_diameter' if primitive else 'hole_diameter'
            append(*match.span(), kind, kind, comparison)
            if inherited_subject is not None:
                requirements[-1]['derivation'] = {'rule': 'preceding_hole_subject.v1',
                                                 'subject_source_span': inherited_subject}
    for match in _RADIUS.finditer(objective):
        primitive = _primitive_subject(objective, *match.span(), primitive_context)
        if primitive and (comparison := dimension_comparison(match)) is not None:
            append(*match.span(), primitive + '_radius', primitive + '_radius', comparison)
    for match in _CENTERED.finditer(objective):
        before = re.split(r'[，,。；;\n]', objective[:match.start()])[-1]
        after = re.split(r'[，,。；;\n]', objective[match.end():], maxsplit=1)[0]
        if re.match(r'\s*(?:在|位于|为|是|is|are|[:：=])?\s*[(（]\s*[±+-]?\d', after, re.I):
            continue  # "hole center (x,y)" supplies a coordinate, not a centering requirement.
        context = before[-20:] + after[:30]
        if not context.strip(' .!?') and match.group().strip().lower() in {'居中', 'centered', 'centred'}:
            clauses = re.split(r'[，,]', re.split(r'[。；;\n]', objective[:match.start()])[-1])
            if len(clauses) > 1:
                context = clauses[-2]
        # An explicit local landmark cannot inherit a plate's global centre.
        local_owner = re.search(r'(?:安装耳|支脚|凸台|安装柱|密封槽|底座|\b(?:ear|lug|foot|boss|post|groove)\b)[^，,。；;\n]{0,12}$',
                                objective[:match.start()], re.I)
        if not local_owner and re.search(r'孔|hole|bore', context, re.I) and re.search(r'板|plate', objective, re.I):
            append(*match.span(), 'hole_position', 'hole_position', {'op': 'eq', 'value': 0., 'unit': 'mm'},
                {'axis': [0, 0, 1], 'frame': 'bounds_center', 'centers_mm': [[0, 0, 0]]})
    through_spans = []
    for clause in re.finditer(r'[^，,。；;\n]+', objective):
        phrase = clause.group().strip()
        predicate = _HOLE_PASSAGE_CLAUSE.fullmatch(phrase)
        if predicate is None:
            continue
        start = clause.start() + len(clause.group()) - len(clause.group().lstrip())
        span = (start, start + len(phrase))
        # A target plate must be part of the source, not introduced solely by
        # this assertion. Component identity is checked by the shared scope
        # binder below; it cannot be borrowed from a generated model.
        if predicate['plate']:
            thicknesses = [r for r in requirements if r['property'] == 'thickness'
                           and r['comparison']['op'] == 'eq']
            components = [r for r in requirements if r['kind'] == 'bounding_box']
            local_target = (re.search(r'板|\bplate\b', objective[:clause.start()], re.I)
                            and len(thicknesses) == 1 and len(components) <= 1)
            if not local_target and span not in (plate_context or {}):
                continue
        through_spans.append(span)
    through_spans.extend(m.span() for m in _THROUGH_HOLE.finditer(objective)
        if not any(a <= m.start() and m.end() <= b for a, b in through_spans))
    for span in through_spans:
        if _negated(objective, span[0]):
            continue
        append(*span, 'hole_through', 'hole_through', {'op': 'eq', 'value': 1., 'unit': 'count'})
    request = design_request
    if request:
        span = request.span('zh' if request['zh'] else 'en')
        subject = re.split(r'[，,。；;\n]', objective[request.end():])[0]
        # Only the requested product can authorize a delivery count. A plate
        # in "板上的孔" or "rib on a plate" is a modifier/location, not the
        # counted subject. Unknown feature counts stay in the inventory.
        if request['zh']:
            subject = subject.rsplit('的', 1)[-1]
            subject = re.split(r'放在|放到|放置|安装(?!支架)|固定在|位于|用于|在', subject, maxsplit=1)[0]
        else:
            subject = re.split(r'\b(?:with|on|in|onto|for|that|which|to)\b', subject, maxsplit=1, flags=re.I)[0]
        products = list(_DESIGN_PRODUCT.finditer(subject))
        # A substring such as 板 in 板状加强筋 cannot establish the head noun.
        # Permit a product followed by the existing dimensional grammar too.
        product_head = any(not (tail := subject[m.end():].strip(' \t.:：')) or any(
            pattern.match(tail) for pattern in (_SCALAR, _BOX_DIMENSIONS, _SUFFIX_DIMENSION, _DIAMETER, _RADIUS))
            for m in products)
        if product_head and not any(
                r['kind'] in {'hole_count', 'solid_count'} and r['source_span'][0] <= span[0] < r['source_span'][1]
                for r in requirements):
            design_requests.append({**reference(*span, 'design'), 'count': 1, 'delivery_unit': 'cad_document'})
            covered.append(span)
    for match in re.finditer(r'不变|保留|保持|preserv\w*|unchanged|remain\s+unchanged|keep\s+.*same', objective, re.I):
        # An explicit retained value is a dimensional assertion. Only implicit
        # preservation needs a sealed prior measurement to supply that value.
        if not any(a <= match.start() and match.end() <= b for a, b in preservation_spans + covered):
            unsupported.append({'source_span': list(match.span()), 'reason': 'preservation_baseline_required'})
    quantity_patterns = [_EXPLICIT_QUANTITY, _OTHER_ENGINEERING_QUANTITY]
    if declared_unit:
        # A global unit authorizes bare values, not the omission of values
        # whose property or scope the parser cannot recognize. Identifiers
        # such as M4, PG7 and FDM 3D are not dimensional assertions.
        # A sentence-ending dot is a boundary; a dot before another digit is
        # not. Keep the full decimal token instead of backtracking to a prefix.
        quantity_patterns.append(re.compile(rf'(?<![a-zA-Z0-9_.]){_NUMBER}(?![a-zA-Z0-9_]|\.\d)'))
    for pattern in quantity_patterns:
        for quantity in pattern.finditer(objective):
            if not any(a <= quantity.start() and quantity.end() <= b for a, b in covered):
                unsupported.append({'source_span': list(quantity.span()), 'reason': 'quantity_property_unbound'})
    # Unit discovery must survive a number grammar miss (e.g. 半厘米). Otherwise
    # successful extraction and its coverage audit can omit the same quantity.
    # The single-character 米 also occurs inside product names. Require a
    # phrase boundary for an unparsed value rather than splitting such words.
    quantity_spans = covered + [tuple(r['source_span']) for r in unsupported] + [m.span() for m in declarations]
    for unit in re.finditer(rf'(?<![a-zA-Z]){_UNIT}(?![a-zA-Z0-9])', objective, re.I):
        if unit.group() == '米' and not re.match(r'$|[\s，,。；;:：]|的|[长宽高厚]', objective[unit.end():]):
            continue
        if not any(a <= unit.start() and unit.end() <= b for a, b in quantity_spans):
            unsupported.append({'source_span': list(unit.span()), 'reason': 'quantity_property_unbound'})
    axes=[(match,frame) for pattern,frame in ((_WORLD_AXIS,'world'),(_LOCAL_AXIS,'selected_object'))
          for match in pattern.finditer(objective)]
    for axis,frame in axes:
        # Bind only a single measurement in the same clause; never delete an
        # explicit world requirement when a rotated model would otherwise pass.
        lo=max([objective.rfind(c,0,axis.start()) for c in ',，;；。\n'])+1
        ends=[objective.find(c,axis.end()) for c in ',，;；。\n']
        hi=min([x for x in ends if x>=0] or [len(objective)])
        selected=[r for r in requirements if lo<=r['source_span'][0] and r['source_span'][1]<=hi
                  and r['kind'] in {'planar_gap','overall_dimension','hole_diameter','hole_depth','hole_count','wall_thickness'}]
        if len(selected)==1 and sum(lo<=other.start() and other.end()<=hi for other,_ in axes)==1:
            selected[0]['scope']={**selected[0]['scope'],'frame':frame,'axis':{'x':[1,0,0],'y':[0,1,0],'z':[0,0,1]}[axis['axis'].lower()]}
            coordinate_start = axis.start()
            if direction := re.search(r'(?:沿|\balong)[ \t]*$', objective[lo:axis.start()], re.I):
                coordinate_start = lo + direction.start()
            selected[0]['coordinate_source_span']=[coordinate_start, axis.end()]
            if frame=='selected_object':
                selection=(verified_state or {}).get('selection_context') or {}
                features=selection.get('features') or []
                if (len(features)!=1 or features[0].get('type') not in {'PartDesign::Body','App::Link'}
                        or selection.get('topology_selector') or not selection.get('parameter_state_sha256')
                        or selection.get('revision_id')!=(verified_state or {}).get('revision_id')):
                    unsupported.append({'source_span':list(axis.span()),'reason':'selected_object_authority_required'})
                else:
                    feature=features[0]
                    selected[0]['scope']['object_ref']={'revision_id':selection['revision_id'],
                        'feature_id':feature['feature_id'],'kernel_name':feature['kernel_name'],'type_id':feature['type'],
                        'parameter_state_sha256':selection['parameter_state_sha256']}
        else:
            unsupported.append({'source_span':list(axis.span()),'reason':'coordinate_authority_ambiguous'})
    for marker in re.finditer(r'世界|world|局部|local\s+(?:frame|coordinate)|坐标|区域|region|(?:[xyz]\s*轴)|\baxis\b',objective,re.I):
        if any(r['kind']=='bounding_box' and r['source_span'][0] <= marker.start()
               and marker.end() <= r['source_span'][1] for r in requirements):
            continue
        if not any(a.start()<=marker.start() and marker.end()<=a.end() for a,_ in axes):
            unsupported.append({'source_span':list(marker.span()),'reason':'coordinate_authority_unbound'})
    for marker in re.finditer(r'所选(?:对象|实体|零件|部件)?|选中(?:的)?(?:对象|实体|零件|部件)|\bselected\s+(?:object|body|component|part)\b',objective,re.I):
        lo=max([objective.rfind(c,0,marker.start()) for c in ',，;；。\n'])+1
        ends=[objective.find(c,marker.end()) for c in ',，;；。\n']
        hi=min([x for x in ends if x>=0] or [len(objective)])
        scoped=[r for r in requirements if lo<=r['source_span'][0] and r['source_span'][1]<=hi]
        if not scoped or any(not r['scope'].get('object_ref') for r in scoped):
            unsupported.append({'source_span':list(marker.span()),'reason':'selected_object_scope_unbound'})
        else:
            for record in scoped:
                record['selection_source_span'] = list(marker.span())
    for owner in source_owners(objective):
        primitive = owner['kind']
        if primitive in {'cylinder', 'sphere'} and not any(r['kind'].startswith(primitive+'_') for r in requirements):
            append(*owner['source_span'], primitive+'_shape', primitive+'_shape',
                   {'op': 'eq', 'value': 1., 'unit': 'count'})
    # Mounting datums contained in the measurement name do not introduce a
    # separate assembly component. Explicit component declarations still own
    # the requirement through the ordinary scope resolver.
    datums = [r['source_span'] for r in requirements if r['kind'] in {'base_pitch_short', 'motor_axis_height'}]
    bind_component_scopes(objective, requirements, unsupported, obligations, source_input_id=source_input_id,
                          external_spans=[*external_spans, *datums])
    for through in [r for r in requirements if r['kind'] == 'hole_through']:
        thickness = [r for r in requirements if r['property'] == 'thickness' and r['comparison']['op'] == 'eq'
                     and r['scope'].get('component_region') == through['scope'].get('component_region')]
        inherited = (plate_context or {}).get(tuple(through['source_span']))
        if not thickness and inherited:
            thickness = [inherited]
        if len(thickness) == 1 and (inherited or re.search(r'板|plate', objective, re.I)):
            append(*through['source_span'], 'hole_depth', 'hole_depth', dict(thickness[0]['comparison']), dict(through['scope']),
                   identity=through['requirement_id'] + '-depth' if through.get('distribution_ref') else None)
            requirements[-1]['derivation'] = {'rule': 'through_plate_thickness.v1',
                                             'source_refs': [thickness[0]['requirement_id']]}
    inventory_hole_populations(objective, requirements, obligations, source_input_id=source_input_id)
    _cube_conflicts(requirements, unsupported)
    resolve_inventory(obligations, requirements, comparison_spans, unsupported, design_requests=design_requests)
    return {'schema_version': 'requirement-extraction.v1', 'requirements': requirements,
            'unsupported': unsupported, 'obligations': obligations,
            **({'source_context': {'schema_version': 'source-context.v1', 'execution_scope': execution_scope,
                'design_requests': design_requests, 'external_references': external_references,
                'unverified_aspects': ['physical_fit', 'clamping_force'] if external_references else []}}
               if design_requests or external_references else {})}


def _cross_source_plate_context(index, sources, extractions, verified_state):
    """Prove a passage against saved fields, then retain their separate authority.

    The joined parse is only a scope/derivation proof. It cannot supply new
    dimensions, units or tolerances: its thickness must already exist in one
    individually parsed source with the same scope and comparison.
    """
    source = sources[index]
    others = [i for i in range(len(sources)) if i != index]
    if (not any(r['property'] == 'thickness' for i in others for r in extractions[i]['requirements'])
            or any(r['property'] == 'thickness' for r in extractions[index]['requirements'])
            or not (_HOLE_PASSAGE_CLAUSE.search(source['text']) or _THROUGH_HOLE.search(source['text']))):
        return {}
    offsets, text = {}, ''
    for i in [*others, index]:
        offsets[i] = len(text)
        text += sources[i]['text'] + '\n'
    proof = extract_requirements(text, verified_state=verified_state,
                                 execution_scope=source.get('execution_scope', 'cad_geometry'))
    if proof['unsupported']:
        return {}
    records = {r['requirement_id']: r for r in proof['requirements']}
    context = {}
    for depth in proof['requirements']:
        derivation = depth.get('derivation', {})
        start, end = depth['source_span']
        if (derivation.get('rule') != 'through_plate_thickness.v1'
                or not offsets[index] <= start < end <= offsets[index] + len(source['text'])
                or depth['scope'].get('component_region') or depth['scope'].get('object_ref')):
            continue
        thickness = records[derivation['source_refs'][0]]
        # Component selectors require a complete cross-field scope resolver;
        # this rule only proves the same single, unselected plate.
        if thickness['scope'].get('component_region') or thickness['scope'].get('object_ref'):
            continue
        for i in others:
            for original in extractions[i]['requirements']:
                if (original['property'] == 'thickness'
                        and [offsets[i] + v for v in original['source_span']] == thickness['source_span']
                        and original['scope'] == thickness['scope']
                        and {k: v for k, v in original['comparison'].items() if k != 'tolerance_source_refs'}
                        == {k: v for k, v in thickness['comparison'].items() if k != 'tolerance_source_refs'}):
                    context[(start - offsets[index], end - offsets[index])] = original
    return context


def extract_source_requirements(objective, *, verified_state=None, requirement_sources=None) -> dict:
    """Structured sources are supplied by the server, never the tool response."""
    sources = requirement_sources if requirement_sources is not None else [
        {'text':objective, 'source_input_id':'objective', 'source_kind':'user'}]
    from app.validation.rectangular_assembly_requirements import extract_rectangular_assembly_sources
    assembly = extract_rectangular_assembly_sources(objective, sources)
    if assembly is not None:
        from app.validation.verification_intent import verification_intent
        intent = verification_intent(sources)
        assembly['unsupported'].extend(intent['unsupported'])
        if intent['notices']:
            assembly['verification_notices'] = intent['notices']
        return assembly
    result = {'schema_version':'requirement-extraction.v1', 'requirements':[], 'unsupported':[], 'obligations':[]}
    submitted_rows = []
    extractions = []
    unit_context = _design_units(sources)
    for source in sources:
        if source['source_kind'] not in {'user','confirmed'} or source['text'] not in objective:
            raise ValueError('requirement source is not part of the frozen submitted input')
        extracted = extract_requirements(source['text'], source_input_id=source['source_input_id'],
                                        source_kind=source['source_kind'], verified_state=verified_state,
                                        execution_scope=source.get('execution_scope', 'cad_geometry'),
                                        unit_context=unit_context)
        extractions.append(extracted)
    subjects = [{**mention, 'source_input_id': s['source_input_id']}
                for s in sources for mention in source_owners(s['text'])]
    owners = {s['kind'] for s in subjects}
    primitive_context = None
    if len(owners) == 1 and owners <= {'cube', 'cylinder', 'sphere'}:
        primitive_context = {'kind': next(iter(owners)), 'subjects': subjects,
            'cube_shape_refs': [r['requirement_id'] for parsed in extractions for r in parsed['requirements']
                                if r['kind'] == 'cube_shape' and not r['scope']]}
    for index, (source, extracted) in enumerate(zip(sources, extractions)):
        plate_context = (_cross_source_plate_context(index, sources, extractions, verified_state)
                         if len(sources) > 1 else {})
        if plate_context or primitive_context and not source_owners(source['text']):
            extracted = extract_requirements(source['text'], source_input_id=source['source_input_id'],
                source_kind=source['source_kind'], verified_state=verified_state,
                execution_scope=source.get('execution_scope', 'cad_geometry'), plate_context=plate_context,
                primitive_context=primitive_context, unit_context=unit_context)
        if context := extracted.get('source_context'):
            merged = result.setdefault('source_context', {'schema_version': 'source-context.v1',
                'execution_scope': 'cad_geometry', 'design_requests': [], 'external_references': [], 'unverified_aspects': []})
            if context['execution_scope'] == 'concept_geometry':
                merged['execution_scope'] = 'concept_geometry'
            for key in ('design_requests', 'external_references', 'unverified_aspects'):
                merged[key].extend(item for item in context[key] if item not in merged[key])
        result['requirements'].extend(extracted['requirements'])
        result['unsupported'].extend({**item, 'source_input_id': source['source_input_id']}
                                     for item in extracted['unsupported'])
        result['obligations'].extend(extracted['obligations'])
        offset = objective.index(source['text'])
        submitted_rows.extend({**r, 'source_span': [offset + value for value in r['source_span']]}
                              for r in extracted['requirements'])
    # Individually valid target and confirmed dimensions can describe
    # incompatible populations. Audit the complete submitted input while
    # preserving each requirement's original authority and local source span.
    cross_source = []
    inventory_hole_populations(objective, submitted_rows, cross_source,
        source_input_id='submitted-objective', cross_source_only=True)
    grouped = {r['requirement_id']: r['hole_group'] for r in submitted_rows if r.get('hole_group')}
    for record in result['requirements']:
        if record['requirement_id'] in grouped:
            record['hole_group'] = grouped[record['requirement_id']]
    resolve_inventory(cross_source, result['requirements'], [], result['unsupported'])
    result['obligations'].extend(cross_source)
    _cube_conflicts(result['requirements'], result['unsupported'])
    if len(sources) > 1 and len(owners) > 1 and owners & {'cube', 'cylinder', 'sphere'}:
        result['unsupported'].extend({'source_input_id': r['source_input_id'], 'source_span': r['source_span'],
            'reason': 'component_scope_unbound'} for r in result['requirements']
            if r['kind'] not in {'solid_count', 'bounding_box'}
            and not r['scope'].get('component_region') and not r['scope'].get('object_ref'))
    from app.validation.verification_intent import verification_intent
    intent = verification_intent(sources)
    result['unsupported'].extend(intent['unsupported'])
    if intent['notices']:
        result['verification_notices'] = intent['notices']
    return result


_LOCAL_FEATURE = re.compile(
    r'凸台|立柱|安装柱|筋|叶片|翅片|[通盲轴螺]?孔|凹槽|内腔|分度圆|节圆|'
    r'\b(?:boss|rib|fin|blade|hole|bore|pocket|slot|pitch circle|bolt circle)s?\b', re.I)


def _local_dimension(text, start, end):
    parts = re.split(r'[，,]', re.split(r'[。；;\n]', text[:start])[-1])
    before = parts[-1]
    after = re.split(r'[，,。；;\n]', text[end:], maxsplit=1)[0]
    if re.search(r'(?:整体|总|外形|overall|total)\s*$', before, re.I):
        return False
    if len(parts) > 1 and re.fullmatch(r'\s*(?:每[个条片根])?(?:高|厚|长|宽)?\s*', before) and re.search(r'凸台|立柱|叶片|翅片|筋', parts[-2]):
        return True
    if (re.search(r'厚|高', before+text[start:end]) and re.search(r'凸台|叶片|翅片|筋|立柱|轮毂', text)
            and re.search(r'底板|背板', ''.join(parts[-2:]) + after)):
        return True
    if re.search(r'厚|高', before+text[start:end]) and re.search(r'总高|整体高', text):
        if re.search(r'底板|底座|背板', before + after):
            return True
    return bool(_LOCAL_FEATURE.search(before) or
                _LOCAL_FEATURE.match(re.sub(r'^\s*的?\s*', '', after)))


def quoted_target_matches(text, quote, value, sources, *, dimension):
    """Only an explicit nominal of the same quantity can extend the server checks."""
    spans = [m.span() for m in re.finditer(re.escape(quote), text)]
    if dimension == 'solids':
        for m in [*_COUNT.finditer(text), *_LABELLED_COUNT.finditer(text)]:
            if m['relation'] or m['kind'].lower().startswith(('孔', 'hole')):
                continue
            raw = m['count'].lower()
            if any(a <= m.start('count') and m.end('count') <= b for a, b in spans):
                return value == (_COUNT_WORDS[raw] if raw in _COUNT_WORDS else number(raw))
        return False
    units = _design_units(sources)
    for m in re.finditer(rf'(?P<number>{_NUMBER})\s*(?P<unit>{_UNIT})?', text, re.I):
        if not any(a <= m.start() and m.end('number') <= b for a, b in spans):
            continue
        left, right = text[:m.start()].rstrip(), text[m.end():].lstrip()
        if (re.search(rf'(?:{_RELATION}|±|[~～–—-]|至|到|to)\s*$', left, re.I) or
                re.match(r'个|条|片|根|处|颗|度|°|英寸|以上|以下|至|到|±|[~～–—-]|[a-zA-Z]{2,}\b', right)
                and not m['unit'] or re.match(r'以上|以下|至|到|±|[~～–—-]', right)):
            continue
        if _local_dimension(text, m.start(), m.end()):
            continue
        label = re.search(r'(长(?:度)?|宽(?:度)?|高(?:度)?|厚(?:度)?|length|width|height|thickness)\s*(?:为|[:：=])?$', left, re.I)
        if label and _PROPERTIES[label[1].lower()][0] != {'x':'length','y':'width','z':'height'}[dimension] and not (
                dimension == 'z' and _PROPERTIES[label[1].lower()][0] == 'thickness'):
            continue
        box = next((b for b in _BOX_DIMENSIONS.finditer(text) if b.start() <= m.start() < b.end()), None)
        if box and box.span(dimension) != m.span('number'):
            continue
        unit = m['unit'] or (box and box['unit']) or units['declared_unit'] or 'mm'
        if units['scale'] is None and re.fullmatch(_DESIGN_UNIT, unit, re.I):
            continue
        if _quantity(m['number'], unit, units['scale']) == (value, 'mm'):
            return True
    return False


def design_constraints(objective, sources):
    """An unresolved owner cannot turn a local dimension into a whole-solid test."""
    extracted = extract_source_requirements(objective, requirement_sources=sources)
    # Component diagnostics span the owner through its particular property.
    # Intervening requirements (including counts) may have their own authority.
    unbound = {(u['source_input_id'], u['source_span'][1]) for u in extracted['unsupported']
               if u['reason'] in {'component_scope_unbound', 'component_scope_ambiguous',
                                  'component_frame_unbound', 'feature_dimension_scope_unbound'}}
    records = {}
    texts = {s['source_input_id']: s['text'] for s in sources}
    for row in extracted['requirements']:
        text = texts[row['source_input_id']]
        if row['kind'].startswith('hole_') and (_negated(text, row['source_span'][0]) or _NEGATED.match(row['source_quote'].strip())):
            continue
        if row['kind'] == 'overall_dimension' and _local_dimension(text, *row['source_span']):
            continue
        if not row.get('hole_group') and (row['source_input_id'], row['source_span'][1]) in unbound:
            prefix = re.split(r'[。；;，,\n]', texts[row['source_input_id']][:row['source_span'][0]])[-1]
            if row['kind'] != 'overall_dimension' or not re.search(r'外形|总$|整体|overall|total', prefix, re.I):
                continue
        records[row['requirement_id']] = row
    # A whole-inventory predicate only applies to a homogeneous population.
    # A scoped group must carry the same quantities before it replaces one.
    for source in sources:
        local = [r for r in records.values() if r['source_input_id'] == source['source_input_id']
                 and r['kind'].startswith('hole_') and not r.get('hole_group')
                 and r['comparison']['op'] == 'eq' and not r.get('tolerance_source_refs')]
        if not local:
            continue
        groups = []
        for quote, group in feature_requirements(source, {}, sources):
            if group['feature'] != 'bore':
                continue
            groups.append(group)
            if group['count'] and group['count'] > 1 and (group.get('layout') == 'corners' or group['centers']):
                for r in local:
                    if (r['kind'] == 'hole_count' and not r['scope'] and r['comparison']['value'] == 1
                            and r['source_quote'].strip() in quote and re.search(r'每|各|each', quote, re.I)):
                        records.pop(r['requirement_id'], None)
        groups = [g for g in groups if g['count'] != 0]
        if len(groups) < 2 or not all(g['count'] for g in groups):
            continue
        fields = {'hole_diameter': 'diameter', 'hole_count': 'count', 'hole_through': 'through', 'hole_depth': 'depth'}
        for r in local:
            field = fields.get(r['kind'])
            if (not r['scope'] and field and (any(g[field] == r['comparison']['value'] for g in groups)
                    or (r.get('derivation') or {}).get('rule') == 'through_plate_thickness.v1')
                    or r['kind'] == 'hole_position' and r['scope'].get('frame') == 'bounds_center'
                    and any(g.get('centered') for g in groups)):
                records.pop(r['requirement_id'], None)
    contract = dict(schema_version='engineering-acceptance.v2', objective=objective,
                    source_context=extracted.get('source_context'))
    bind_verification_intent(contract, sources)
    return records, contract


def explicit_extents(source, sources):
    """Supplement whole-part targets only for unambiguous planar stock and round envelopes."""
    text = source['text']
    units = _design_units(sources)
    if units['declarations'] and not units['declared_unit']:
        return
    unit = units['declared_unit'] or 'mm'
    boxes = list(_BOX_DIMENSIONS.finditer(text))
    if len(boxes) == 1:
        box = boxes[0]
        prefix = re.split(r'[，,。；;\n]', text[:box.start()])[-1]
        stock = r'底板|背板|矩形板|平板|板材?|外形'
        if ((re.search(rf'(?:{stock})\s*(?:尺寸)?\s*(?:为|[:：])?\s*$', prefix)
                or re.match(rf'的?\s*(?:{stock})', text[box.end():]))
                and not _negated(text, box.start()) and not re.search(_RELATION, prefix, re.I)):
            for axis in 'xy' if re.search(r'底板|背板|凸台|柱|筋|翅片|叶片', text) else 'xyz':
                size, kind = _quantity(box[axis], box['unit'] or unit, units['scale'])
                if kind == 'mm' and size > 0:
                    yield axis, size, box[0]
    outer = list(re.finditer(rf'(?:外径|(?:法兰|圆盘|圆板|背板|圆环)的?直径|outer diameter)\s*(?:为|[:：=])?\s*'
                             rf'({_NUMBER})\s*({_METRIC_UNIT})?', text, re.I))
    if len(outer) != 1:
        return
    diameter = outer[0]
    if (_negated(text, diameter.start()) or _local_dimension(text, *diameter.span())
            or re.match(r'\s*(?:±|[~-]|至|到|以上|以下)', text[diameter.end():])
            or re.search(rf'(?:{_RELATION})\s*$', text[:diameter.start()], re.I)
            or re.search(r'沿\s*[+-]?[XY]\s*(?:轴|建模)|装配|组件', text, re.I)):
        return
    value, kind = _quantity(diameter[1], diameter[2] or unit, units['scale'])
    if kind == 'mm' and value > 0:
        for axis in 'xy':
            yield axis, value, diameter[0]
    thickness = re.match(rf'[\s，、,]+厚(?:度)?\s*(?:为|[:：=])?\s*({_NUMBER})\s*({_METRIC_UNIT})?', text[diameter.end():])
    if thickness and not re.search(r'凸台|轮毂|总高|立柱|叶片|筋|翅片|突出|凸出', text):
        end = diameter.end()+thickness.end()
        value, kind = _quantity(thickness[1], thickness[2] or unit, units['scale'])
        if kind == 'mm' and value > 0 and not re.match(r'\s*(?:±|[~-]|至|到|以上|以下)', text[end:]):
            yield 'z', value, text[diameter.start():end]


def _centers(text, scale):
    points = []
    for x, y in re.findall(r'[(（]\s*([±+-]?\d+(?:\.\d+)?)\s*[,，]\s*([±+-]?\d+(?:\.\d+)?)\s*[)）]', text):
        def values(value):
            size = float(value.lstrip('±')) * scale
            return (size, -size) if value.startswith('±') else (size,)
        points.extend(product(values(x), values(y)))
    return list(dict.fromkeys(points))


def feature_requirements(source, records, sources):
    """Extract measurable groups, leaving construction and other intent to the agent."""
    text = source['text']
    units = _design_units(sources)
    if not units['declared_unit'] and units['declarations']:
        return
    unit = units['declared_unit'] or 'mm'
    if 'unit' in unit.lower() and units['scale'] is None:
        return
    scale = _quantity(1, unit, units['scale'])[0]
    kinds = {r['kind'] for r in records.values() if r['source_input_id'] == source['source_input_id']}

    def length(fragment, label):
        m = re.search(rf'(?:{label})\s*(?:为|[:：=])?\s*({_NUMBER})\s*({_UNIT})?', fragment, re.I)
        if not m or re.match(r'±|[~-]|至|到|以上|以下|英寸|[a-zA-Z]', fragment[m.end():]):
            return None
        u = m[2] or unit
        if re.fullmatch(_DESIGN_UNIT, u, re.I) and units['scale'] is None:
            return None
        try:
            value, kind = _quantity(m[1], u, units['scale'])
        except ValueError:
            return None
        return value if kind == 'mm' and 0 < value < math.inf else None

    # A comma introducing another size doesn't end the feature noun phrase.
    clause_break = re.compile(r'[。；;]|[，,](?!\s*(?:孔?深|depth|直径|孔径|[ØøΦφ]|diameter))', re.I)

    def count(fragment, nouns):
        # Bind the closest quantity to its own noun. A count in an earlier
        # clause (or the diameter preceding the noun) has a different owner.
        noun = re.search(nouns, fragment, re.I)
        if not noun:
            return None
        prefix = clause_break.split(fragment[:noun.start()])[-1]
        matches = list(re.finditer(rf'(?<![.高厚径深\dØøΦφ])({COUNT_VALUE})\s*[个处根条片道枚]', prefix, re.I))
        m = matches[-1] if matches else re.search(rf'(?<![.\d])({COUNT_VALUE})\s*$', prefix, re.I)
        if not m or re.search(r'(?:高|厚|径|深|[ØøΦφ]|diameter|depth)\s*$', prefix[:m.start()], re.I):
            return None
        raw = m[1].lower()
        try:
            value = _COUNT_WORDS[raw] if raw in _COUNT_WORDS else number(raw)
        except ValueError:
            return None
        return int(value) if value > 0 else None

    locations, parent_count, parent_layout = [], None, None
    bore_word = r'通孔|盲孔|轴孔|贯[穿通](?:的)?孔|through[ -]holes?|blind holes?'
    projection = r'凸台|柱子|立柱|筋|翅片|叶片|(?<=根)一体圆柱|(?<=根)圆柱|\b(?:ribs?|fins?|boss(?:es)?|blades?)\b'
    support = next((b for b in _BOX_DIMENSIONS.finditer(text) if
                    re.search(r'(底板|背板)\s*$', text[:b.start()]) or
                    re.match(r'的?\s*(底板|背板)', text[b.end():])), None)
    base = _quantity(support['z'], support['unit'] or unit, units['scale'])[0] if support else None
    corners = r'(?:四|4)\s*(?:个)?角|four corners'
    if re.search(r'圆(?:盘|法兰|背板|板|环)|\b(?:disc|disk)\b', text, re.I):
        for axis, value, quote in explicit_extents(source, sources):
            if axis == 'x' and not _BOX_DIMENSIONS.search(quote):
                yield quote, dict(feature='outer_cylinder', diameter=value)
    sentences = list(re.finditer(r'(?:\.(?=\d)|[^。；;.\n])+', text))
    for index, span in enumerate(sentences):
        sentence = span[0]
        if re.search(_RELATION, sentence, re.I):
            continue
        raised = re.search(projection, sentence, re.I)
        if raised and not _negated(sentence, raised.start()):
            group = re.split(r'[，,](?=[^，,]*?(?:通孔|盲孔))', sentence)[0]
            start = max(group.rfind('，', 0, raised.start()), group.rfind(',', 0, raised.start())) + 1
            group = group[start:]
            n = count(group, projection)
            layout = 'corners' if re.search(corners, group, re.I) else None
            if layout and (n is None or n == 1 and re.search(r'各|每|each', group, re.I)):
                n = 4
            if n:
                # Consecutive layout sentences may qualify this same array.
                # Stop before another group, a different feature or a negation.
                if sentence.endswith(group):
                    for following in sentences[index+1:]:
                        more = following[0]
                        if (not re.match(rf'\s*(?:每|各|最外侧)?(?:根|条|片|个)?(?:{projection})', more, re.I)
                                or not re.search(r'沿|中心线|间距|贯穿|along|pitch', more, re.I)
                                or re.search(bore_word, more, re.I) or _NEGATED.search(more)
                                or re.search(_RELATION, more, re.I) or count(more, projection)):
                            break
                        group = text[span.start()+start:following.end()]
                points = _centers(group, scale)
                locations = points if len(points) == n else []
                parent_count, parent_layout = n, layout
                equal = bool(re.search(r'均布|等间距|均匀|evenly spaced', group, re.I))
                limits = None
                sweep = first = None
                direction = re.search(r'(?:沿|along)\s*([xy])\b\s*(?:轴|方向)?\s*(均布|均匀|排列|分布|布置|等距|等间距|evenly|spaced)?', group, re.I | re.ASCII)
                if direction:
                    axis = direction[1].lower()
                    layout = axis if direction[2] else ('y' if axis == 'x' else 'x')
                    values = re.findall(rf'{layout}\s*=\s*([+-]?\d+(?:\.\d+)?)', group, re.I)
                    if len(values) == 2:
                        limits = sorted(float(v)*scale for v in values)
                turn = re.search(r'(逆时针|顺时针|counterclockwise|clockwise)[^\d。；]*?(\d+(?:\.\d+)?)\s*(?:°|度|degrees?)', text, re.I)
                if turn and re.search('叶片|blade', group, re.I) and len(re.findall(r'逆时针|顺时针|(?:counter)?clockwise', text, re.I)) == 1:
                    layout = 'radial'
                    sign = -1 if turn[1].lower() in ('顺时针', 'clockwise') else 1
                    sweep = sign*float(turn[2])
                    if re.search(r'从\s*[-−]Z\s*看', text, re.I):
                        sweep *= -1
                    initial = re.search(r'[从由]\s*([+-][xy])\s*(?:方向)?起', text, re.I)
                    if initial:
                        first = ('+X', '+Y', '-X', '-Y').index(initial[1].upper())*90
                    offset = text.index(group)
                    group = text[min(offset, turn.start()):max(offset+len(group), turn.end())]
                spacing_axis = re.search(r'([xy])\s*(?:向|方向|轴)?\s*中心(?:线)?(?:间)?距', group, re.I)
                yield group, dict(feature='projection', count=n, centers=locations,
                                  depth=length(group, r'(?<!总)高(?:度)?|height'),
                                  diameter=length(group, '直径|diameter') if '柱' in group or '凸台' in group else None,
                                  width=length(group, '厚(?:度)?|thickness') if layout in ('x','y') or '平行' in group else None,
                                  layout=layout, limits=limits, base_thickness=base, equally_spaced=equal,
                                  spacing=length(group, '中心(?:线)?间距|中心距|pitch'),
                                  spacing_axis=spacing_axis[1].lower() if spacing_axis else None,
                                  full_span=True if re.search(r'贯穿(?:整个|全|(?=[，,。；;]|$))|全[宽长]|full (?:width|length)', group, re.I) else None,
                                  sweep_degrees=sweep, start_degrees=first)
        cavity = re.search(r'内腔|凹槽|凹腔|pocket', sentence, re.I)
        if cavity and not _negated(sentence, cavity.start()) and re.search(r'矩形|长方形|rectangular', sentence, re.I):
            desc = sentence[cavity.start():]
            rect = re.search(rf'(\d+(?:\.\d+)?)\s*[×x*]\s*(\d+(?:\.\d+)?)\s*({_METRIC_UNIT})?', desc, re.I)
            if rect:
                factor = _quantity(1, rect[3])[0] if rect[3] else scale
                yield sentence, dict(feature='pocket', size=[float(rect[i])*factor for i in (1,2)],
                                     centered=True if re.search('居中|中心|cent(?:er|re)ed', sentence, re.I) else None,
                                     depth=length(desc, '深(?:度)?|depth'))
        for clause in re.split(r'(?<=圆角)[，,]', sentence) if re.search('圆角|fillet', sentence, re.I) else ():
            radius = length(clause, r'\bR|R(?=\s*\d)')
            if radius and not _negated(clause, clause.find('R')):
                surface = ('cylinder' if re.search(r'直线边|竖棱|直边', clause)
                           else 'torus' if '圆边' in clause else None)
                yield clause, dict(feature='blend', radius=radius, surface=surface,
                                   count=count(clause, r'棱|边') if surface and not raised else None)
        # Preserve coordinate pairs and depth clauses, including before a
        # negated request. Do not reuse the stock or pitch circle diameter.
        start = 0
        holes = list(re.finditer(bore_word, sentence, re.I))
        for i, hole in enumerate(holes):
            stop = len(sentence)
            if i+1 < len(holes):
                between = sentence[hole.end():holes[i+1].start()]
                # Trailing dimensions belong to the first bore. A new feature
                # clause starts at the separator before its owner or quantity.
                separators = list(re.finditer(r'[，,](?![^()（）]*[)）]|\s*(?:孔?深|depth))|\b(?:and|or|but)\b|另开|而是', between, re.I))
                comma = next((s for s in separators if _NEGATED.match(between[s.end():].lstrip())),
                             separators[0] if separators else None)
                if not comma:
                    break
                stop = hole.end()+comma.start()
            offset = start
            group = sentence[offset:stop]
            start = stop+1
            if _negated(sentence, hole.start()):
                prefix = _BREAK.split(sentence[:hole.start()])[-1]
                excluded = sentence[hole.start()-len(prefix):stop]
                points = _centers(excluded, scale)
                if points or not re.search(r'左|右|侧|顶|底|角|[个处]', excluded):
                    yield excluded, dict(feature='bore', count=0, diameter=length(excluded, r'直径|孔径|[ØøΦφ]|diameter'),
                                         centers=points, centered=True if not points and _CENTERED.search(excluded) else None,
                                         through=not bool(re.search('盲孔|blind', hole[0], re.I)))
                continue
            pitch = re.search(rf'(?:直径\s*{_NUMBER}\s*(?:{_UNIT})?\s*的?\s*(?:分度圆|节圆)|(?:分度圆|节圆|PCD)\s*(?:直径)?\s*{_NUMBER}\s*(?:{_UNIT})?)', group, re.I)
            points = _centers(group, scale)
            blind = bool(re.search('盲孔|blind hole', group, re.I))
            ring = length(pitch[0], r'直径|PCD|分度圆|节圆') if pitch else None
            segment = group[pitch.end():] if pitch else group
            if not pitch and not points:
                prefix = segment[:hole.start()-offset]
                segment = clause_break.split(prefix)[-1] + segment[len(prefix):]
            diameter = length(segment, r'直径|孔径|[ØøΦφ]|diameter')
            n = count(segment, bore_word)
            each = re.search('每(?:根|个|处)|each ', group, re.I)
            layout = 'corners' if re.search(corners, segment, re.I) else None
            if each and parent_count and n in (None, 1):
                points, n, layout = locations, parent_count, parent_layout
            elif layout and n in (None, 1):
                n = 4
            centered = not (points or pitch or each) and bool(re.search(r'中心|居中|cent(?:er|re)ed', segment, re.I))
            if centered and n is None:
                n = 1
            if (not pitch and not points and not blind and not layout and not each and 'hole_through' in kinds
                    and (not centered or 'hole_position' in kinds)):
                continue
            if ring is not None and n and len(points) == 1 and '均布' in group:
                angle = math.atan2(points[0][1], points[0][0])
                points = [(ring/2*math.cos(angle+math.tau*i/n), ring/2*math.sin(angle+math.tau*i/n))
                          for i in range(n)] if n <= 512 else []
            entrance = None
            if blind:
                if re.search(r'上表面|顶面|柱顶|向下|from (?:the )?top', segment, re.I):
                    entrance = '+z'
                elif re.search(r'下表面|底面|向上|from (?:the )?bottom', segment, re.I):
                    entrance = '-z'
            if diameter or points or n or blind:
                yield group, dict(feature='bore', diameter=diameter, through=not blind,
                                  depth=length(segment, '深(?:度)?|depth') if blind else None,
                                  count=n or len(points) or None, centers=points, centered=centered or None,
                                  entrance=entrance, layout=layout, on_projection=True if each and parent_count else None,
                                  pitch_diameter=ring, equally_spaced=bool(pitch and '均布' in group))


def bind_bore_inventory(checks):
    bores = [c for c in checks if (c.get('pattern') or {}).get('feature') == 'bore' and c['pattern'].get('count') != 0]
    if bores and all(c['pattern'].get('count') for c in bores) and not any(c['kind'] == 'hole_count' for c in checks):
        bores[0]['pattern'] = dict(bores[0]['pattern'], total_bores=sum(c['pattern']['count'] for c in bores))


def measured_feature_change(objective, sources, state):
    """Rebind a single explicit old-to-new dimension on a sealed feature group.

    Only scoped edits can inherit the remaining checks. The agent still inspects
    and edits the current document, and every inherited check runs on the new STEP.
    """
    baseline = (state or {}).get('verified_acceptance')
    if (not baseline or baseline.get('revision_id') != state.get('revision_id') or state.get('selection_context')
            or len(sources or ()) != 1 or sources[0].get('execution_scope') != 'cad_geometry'
            or not re.search(r'只|仅|其余不变|其他不变|\bonly\b', objective, re.I)):
        return
    # Recompute the material delta from the latest STEP, never inherit the
    # previous edit's target volume as a requirement on this edit.
    rows = [r for r in baseline['measurements']
            if (r['kind'], r['check_id']) != ('volume', 'preserved-material')]
    if not any(r.get('pattern') for r in rows):
        return
    labels = {'直径': 'diameter', '孔径': 'diameter', 'diameter': 'diameter', '半径': 'radius',
              'radius': 'radius', '深度': 'depth', '深': 'depth', 'depth': 'depth', '宽度': 'width', 'width': 'width'}
    label = '|'.join(labels)
    changes = list(re.finditer(
        rf'(?P<field>{label})\s*(?:由|从|from)?\s*({_NUMBER})\s*({_METRIC_UNIT})?\s*'
        rf'(?:改为|改成|调整为|扩至|增至|减至|缩至|to)\s*(?:{label})?\s*({_NUMBER})\s*({_METRIC_UNIT})?'
        r'(?![\d.a-zA-Z±])', objective, re.I))
    if len(changes) != 1 or re.search(_RELATION, objective, re.I):
        return
    m = changes[0]
    field = labels[m['field'].lower()]
    unit = _design_units(sources)['declared_unit'] or m[5] or m[3]
    if not unit:
        return
    old, new = (_quantity(m[i], m[i+1] or unit) for i in (2, 4))
    if old[1] != 'mm' or new[1] != 'mm' or old == new or new[0] <= 0:
        return
    # Match the target against the frozen group in the revision's own frame.
    # A previous dimension alone cannot identify a member of an array.
    before, after = objective[:m.start()], objective[m.end():]
    subject = before + after
    # A following location may select the edit or identify what to keep.
    # Leave conflicting or multi-action requests to the planner.
    exclude = re.search(r'除[^。；]*?外|except\b|excluding\b', subject, re.I)
    locations = [clause for part in (before, after) for clause in _BREAK.split(part) if _centers(clause, 1)]
    reserved = [c for c in locations if _NEGATED.search(c) or re.search(r'保留|保持|不变|不改|preserve|keep', c, re.I)]
    if reserved:
        if len(reserved) != len(locations):
            return
        exclude = True
    if _negated(objective, m.start()):
        return
    points = _centers(subject, _quantity(1, unit)[0])
    matches = [r for r in rows if (r.get('pattern') or {}).get(field) == old[0]]
    if re.search(r'孔|\b(?:hole|bore)s?\b', subject, re.I):
        matches = [r for r in matches if r['pattern']['feature'] == 'bore']
    if points:
        matches = [r for r in matches if all(any(math.dist(p, q) < 1e-6
                   for q in r['pattern'].get('centers', ())) for p in points)]
    if len(matches) != 1 or any(r['kind'] not in {'overall_dimension', 'solid_count', 'feature_pattern', 'bounding_box'}
                                or r['check_id'] == 'preserved-material' for r in rows):
        return
    target = matches[0]['pattern']
    centers = target.get('centers') or []
    n = target.get('count')
    quantity = re.search(rf'({COUNT_VALUE})\s*(?:个|处|根|条|\s+holes?\b)', subject, re.I)
    if quantity and (not points or quantity.start() < m.start()) and not exclude:
        raw = quantity[1].lower()
        if (_COUNT_WORDS[raw] if raw in _COUNT_WORDS else number(raw)) != (len(points) or n):
            return
    # A noun phrase can reference one member even when only one group
    # has this diameter. Leave unbound references to the planner.
    if not points and n != 1 and not quantity and not re.search(
            rf'全[部体]|所有|整组|\ball\b|(?:将|把)\s*{_HOLE_CLASS_ZH}孔(?:的)?\s*(?:[，,。]|$)', subject, re.I):
        return
    if not points and n != 1 and re.search(
            r'首|第|末|左|右|前|后|最|单个|其中|坐标|[XY]\s*=|\b(?:first|last|left|right|single|one)\b', subject, re.I):
        return
    retained = []
    if points:
        if target['feature'] != 'bore' or len(centers) != n:
            return
        retained = [p for p in centers if not any(math.dist(p, q) < 1e-6 for q in points)]
        if len(retained)+len(points) != n:
            return
        if exclude:
            if not retained:
                return
            points, retained = retained, points
    elif exclude:
        return

    used = {r['check_id'] for r in rows}

    def available_id(base):
        candidate = base
        index = 1
        while candidate in used:
            index += 1
            candidate = f'{base}-{index}'
        used.add(candidate)
        return candidate

    checks = []
    for row in rows:
        pattern = row.get('pattern')
        if row is matches[0]:
            pattern = {**pattern, field: new[0]}
            if retained:
                # Exact coordinates preserve the full array. Neither subset
                # by itself needs to span four corners or a full circle.
                pattern.update(count=len(points), centers=points, equally_spaced=False, layout=None)
        checks.append(dict(check_id=row['check_id'], kind=row['kind'], scope=row['scope'],
                           **({'pattern': pattern} if pattern else {}),
                           comparison=dict(op='eq', value=0 if row['kind'] == 'bounding_box' else row['values'][0],
                                           unit='mm' if row['kind'] in {'overall_dimension','bounding_box'} else 'count'),
                           binding_ref=sources[0]['source_input_id'], source_kind=sources[0]['source_kind'],
                           description=f"{row['kind']} ({row['check_id']})", source_quote=objective))
        if row is matches[0] and retained:
            checks.append({**checks[-1], 'check_id': available_id(row['check_id']+'-preserved'),
                           'description':'保留未选中的孔位及尺寸',
                           'pattern':{**target, 'centers':retained, 'count':len(retained),
                                      'equally_spaced':False, 'layout':None}})
    bind_bore_inventory(checks)
    if target['feature'] == 'bore' and (bounds := baseline.get('bounds_mm')) and not any(
            c['kind'] == 'bounding_box' for c in checks):
        region = {f'{side}_mm': [bounds[f'{axis}_{side}'] for axis in 'xyz'] for side in ('min','max')}
        checks.append(dict(check_id=available_id('preserved-bounds'), kind='bounding_box', scope={'component_region':region},
                           comparison=dict(op='eq', value=0, unit='mm'), description='保留原实体的空间范围',
                           binding_ref=sources[0]['source_input_id'], source_kind=sources[0]['source_kind'],
                           source_quote=objective))
    # A local diameter change removes (or restores) a cylindrical annulus.
    # Use the kernel's volume tolerance, including for blind holes.
    if (target['feature'] == 'bore' and field == 'diameter' and target.get('depth')
            and n and len(centers) == n and baseline.get('volume_mm3')):
        delta = math.pi / 4 * (new[0]**2 - old[0]**2) * target['depth'] * (len(points) or n)
        expected = baseline['volume_mm3'] - delta
        if expected <= 0 or not math.isfinite(expected):
            return
        checks.append(dict(check_id='preserved-material', kind='volume', scope={},
                           comparison=dict(op='eq', value=expected, unit='mm3'),
                           description='仅改变指定圆孔的材料体积', binding_ref=sources[0]['source_input_id'],
                           source_kind=sources[0]['source_kind'], source_quote=objective))
    contract = dict(schema_version='engineering-acceptance.v2', objective=objective, checks=checks)
    bind_verification_intent(contract, sources)
    return contract


def _preview_dimensions(objective, rows):
    if not any(row['comparison']['unit'] in {'mm', 'mm3'} for row in rows):
        return ''
    if len(objective.strip()) <= 1500:
        return objective.strip()

    # Retain original clauses containing dimensions, their owners and unit
    # declarations. Sentence-ending periods and decimal points differ here.
    spans = {tuple(ref['source_span']) for ref in [*rows, *source_owners(objective)]}
    for row in rows:
        spans.update(tuple(unit['source_span']) for unit in row.get('unit_sources', ()))
        if 'coordinate_source_span' in row:
            spans.add(tuple(row['coordinate_source_span']))
    clauses = [clause.span() for clause in re.finditer(r'(?:\.(?=\d)|[^，,。；;.！!？?\n])+', objective)
               if any(start < clause.end() and end > clause.start() for start, end in spans)]
    for ranges in (clauses, sorted(spans)):
        fragments = []
        for start, end in ranges:
            if fragments and (start <= fragments[-1][1] or
                              not objective[fragments[-1][1]:start].strip(' \t\r\n，,。；;.！!？?')):
                fragments[-1] = (fragments[-1][0], max(end, fragments[-1][1]))
            else:
                fragments.append((start, end))
        dimensions = '\n'.join(objective[start:end].strip() for start, end in fragments)
        if len(dimensions) <= 1500:
            return dimensions
    return ''


def preview_requirements(objective):
    """Intake assistance from the same source semantics used before freezing.

    This is neither a frozen contract nor evidence of physical fit. Submission
    re-extracts the saved fields and validates every proposed acceptance check.
    """
    parsed = extract_source_requirements(objective)
    rows = parsed['requirements']
    dimensions = _preview_dimensions(objective, rows)
    kinds = {r['kind'] for r in rows}
    axes = {tuple(r['scope']['axis']) for r in rows if r['kind'] == 'overall_dimension'}
    assembly = {r['scope']['assembly_measurement'] for r in rows if r['kind'] == 'assembly_dimension'}
    complete = bool(dimensions and not parsed['unsupported'] and (
        {'cube_shape', 'cube_edge'} <= kinds or kinds & {'sphere_radius', 'sphere_diameter'}
        or 'cylinder_height' in kinds and kinds & {'cylinder_radius', 'cylinder_diameter'}
        or {(1, 0, 0), (0, 1, 0), (0, 0, 1)} <= axes
        or {'envelope_length', 'envelope_width', 'envelope_height'} <= assembly))
    return {'dimensions': dimensions, 'complete': complete}


def bind_source_quotes(objective, acceptance, *, verified_state=None, requirement_sources=None):
    """Restore exact text for known references without changing their meaning."""
    extracted = extract_source_requirements(objective, verified_state=verified_state,
                                            requirement_sources=requirement_sources)
    # Source context is server-owned provenance. Never preserve a model-created
    # context: it can invent a concept scope or external reference that was not
    # present in the frozen user input. Replace it with the extracted context,
    # or remove it when the submitted input has no context at all.
    if extracted.get('source_context'):
        acceptance['source_context'] = extracted['source_context']
    else:
        acceptance.pop('source_context', None)
    records = {r['requirement_id']: r for r in extracted['requirements']}
    delivery_quotes = {
        reference['source_quote']
        for reference in extracted.get('source_context', {}).get('design_requests', [])
        if reference.get('count') == 1 and reference.get('delivery_unit') == 'cad_document'
    }
    if delivery_quotes:
        acceptance['checks'] = [
            check for check in acceptance.get('checks', [])
            if not (
                check.get('kind') == 'solid_count'
                and check.get('source_kind', 'user') in {'user', 'confirmed'}
                and check.get('binding_ref') not in records
                and check.get('source_quote') in delivery_quotes
                and check.get('comparison', {}).get('op') == 'eq'
                and check.get('comparison', {}).get('value') == 1
                and check.get('comparison', {}).get('unit') == 'count'
            )
        ]
    for check in acceptance.get('checks', []):
        record = records.get(check.get('binding_ref')) if isinstance(check, dict) else None
        if record and check.get('source_kind', 'user') == record['source_kind']:
            check['source_quote'] = record['source_quote']
    return extracted


def bind_acceptance_proposal(objective, acceptance, *, verified_state=None, requirement_sources=None):
    """Attach server authority to a NEW, unfrozen model proposal.

    Source context and quotes are derived from saved inputs, not provider output.
    Property, comparison, units, scope and coverage still undergo independent
    validation. Never call this on a persisted acceptance contract or evidence.
    Old provider receipts may contain source_context; it has no authority here.
    """
    extracted = bind_source_quotes(objective, acceptance, verified_state=verified_state,
                                   requirement_sources=requirement_sources)
    sources = requirement_sources if requirement_sources is not None else [
        {'source_input_id':'objective', 'source_kind':'user', 'text':objective}]
    saved = {source['source_input_id']: source for source in sources}
    quotes = {row.get('requirement_id') or row['obligation_id']: saved[row['source_input_id']]
              for row in [*extracted['requirements'], *extracted['obligations']]}
    for check in acceptance.get('checks', []):
        ref = check.get('binding_ref')
        kind = check.get('source_kind', 'user')
        if kind == 'assumption':
            check['required'] = False
            continue
        source = quotes.get(ref) or saved.get(ref)
        if source is None or source['source_kind'] != kind or not check.get('source_quote') or check['source_quote'] not in source['text']:
            raise RequirementBindingError('requirement_binding_mismatch', 'quote the saved user input or answer that supplies this check')
        if ref in saved:
            matches = [r['requirement_id'] for r in extracted['requirements']
                       if r['source_input_id'] == ref and r['kind'] == check.get('kind')
                       and r['source_quote'] in check['source_quote']]
            if len(matches) == 1:
                check['binding_ref'] = matches[0]
        check['required'] = True
    if extracted.get('source_context'):
        acceptance['source_context'] = extracted['source_context']
    else:
        acceptance.pop('source_context', None)
    bind_verification_intent(acceptance, sources)
    return {row['requirement_id']: row for row in extracted['requirements']}


def require_bound_sources(objective, *, verified_state=None, requirement_sources=None):
    extracted = extract_source_requirements(objective, verified_state=verified_state, requirement_sources=requirement_sources)
    if extracted['unsupported']:
        sources = {s['source_input_id']: s['text'] for s in requirement_sources or [
            {'source_input_id': 'objective', 'text': objective}]}
        diagnostics = []
        for item in extracted['unsupported']:
            source_id = next((o['source_input_id'] for o in extracted['obligations']
                              if o['obligation_id'] == item.get('obligation_id')), item.get('source_input_id', 'objective'))
            text = sources.get(source_id, objective)
            start, end = item['source_span']
            before = max(text.rfind(c, 0, start) for c in ',，;；。\n') + 1
            after = min([pos for c in ',，;；。\n' if (pos := text.find(c, end)) >= 0] or [len(text)])
            diagnostics.append({**item, 'source_quote': text[start:end], 'source_clause': text[before:after]})
        clauses = list(dict.fromkeys(d['source_clause'] for d in diagnostics))
        reasons = list(dict.fromkeys(d['reason'] for d in diagnostics))
        message = '当前无法完整核验这些条件，尚未执行建模：' + '；'.join(c[:120] for c in clauses[:5])
        message += '。原因：' + '、'.join(reasons[:8])
        if len(clauses) > 5:
            message += f'；另有 {len(clauses)-5} 处条件，完整诊断已保存。'
        # Model jobs persist ApplicationError.details separately from their
        # 4,000-character public message, including after worker recovery.
        raise SourceRequirementUnavailable('engineering_verification_unavailable', message,
            details={'schema_version':'source-diagnostics.v1', 'diagnostics':diagnostics})
    return extracted


def _normalize_source_context(context):
    """Treat an explicitly empty source context as the omitted context.

    The planner schema permits an empty object for an optional context field.
    It carries no provenance and must not differ from the server's ``None``.
    Populated contexts remain typed values so all source references are still
    compared exactly.
    """
    if context is None:
        return None
    normalized = context if isinstance(context, SourceContextV1) else SourceContextV1.model_validate(context)
    if (normalized.execution_scope == 'cad_geometry'
            and not (normalized.design_requests or normalized.external_references or normalized.unverified_aspects)):
        return None
    return normalized


def validate_requirement_bindings(objective, contract, verified_state=None, *, confirmed_sources=(), requirement_sources=None) -> dict:
    """Bind every recognized explicit condition before CAD dispatch, or reject.

    Preservation requires independent evidence sealed into the exact revision;
    parameter labels and nominal values never substitute for measured geometry.
    """
    extracted = require_bound_sources(objective, verified_state=verified_state, requirement_sources=requirement_sources)
    expected_context_raw = extracted.get('source_context')
    expected_context = _normalize_source_context(expected_context_raw)
    submitted_context = _normalize_source_context(contract.source_context)
    if submitted_context != expected_context:
        raise RequirementBindingError('requirement_binding_mismatch', 'source context differs from saved user input')
    if [n.model_dump(mode='json') for n in contract.verification_notices] != extracted.get('verification_notices', []):
        raise RequirementBindingError('requirement_binding_mismatch', 'verification notices differ from saved user input')
    records = {r['requirement_id']: r for r in extracted['requirements']}
    for source in confirmed_sources:
        if source['source_kind'] != 'confirmed':
            raise ValueError('confirmed source must come from a saved server confirmation')
        rows = extract_requirements(source['text'], source_input_id=source['source_input_id'], source_kind='confirmed')
        if rows['unsupported']:
            raise RequirementBindingError('engineering_verification_unavailable', 'confirmed source contains unbound conditions')
        records.update((r['requirement_id'], r) for r in rows['requirements'])
    bindings = validate_requirement_checks(contract.checks, records)
    return {'schema_version': 'requirement-bindings.v1', 'status': 'bound',
            'requirements_digest': canonical_sha256({'objective': objective}),
            'acceptance_digest': contract.digest(), 'bindings': bindings,
            'source_obligations': extracted['obligations'],
            **({'source_context': expected_context_raw} if expected_context else {}),
            'comparison_policy_id': contract.comparison_policy_id}


def validate_requirement_checks(checks, records):
    bindings, covered = [], set()
    for check in checks:
        if check.source_kind == 'assumption':
            if check.binding_ref in records:
                raise RequirementBindingError('requirement_binding_mismatch', 'explicit requirement cannot become an assumption')
            if check.comparison.op == 'eq' and (check.comparison.tolerance_minus or check.comparison.tolerance_plus):
                raise RequirementBindingError('requirement_tolerance_unbound', 'assumption cannot authorize engineering tolerance')
            continue
        record = records.get(check.binding_ref)
        if record is None:
            raise RequirementBindingError('engineering_verification_unavailable', f'{check.check_id}: no recognized property source')
        if record['source_kind'] != check.source_kind:
            raise RequirementBindingError('requirement_binding_mismatch', f'{check.check_id}: confirmed source is not server verified')
        if record['source_quote'] not in check.source_quote or check.kind != record['kind']:
            alternatives = [r['requirement_id'] for r in records.values() if r['kind'] == check.kind]
            raise RequirementBindingError('requirement_binding_mismatch',
                f"{check.check_id}: property/source differs: binding_ref {check.binding_ref} "
                f"expected {record['kind']} quoting {record['source_quote']!r}, got {check.kind}. "
                f"Source references for {check.kind}: {alternatives}. Retain every required source "
                'and its exact comparison and scope; correct the proposal, do not remove a check.')
        actual, expected = check.comparison.model_dump(mode='json'), record['comparison']
        if actual['op'] != expected['op']:
            raise RequirementBindingError('requirement_comparison_mismatch', f'{check.check_id}: comparison differs from source')
        if any(actual.get(key) != expected.get(key) for key in ('value', 'lower', 'upper', 'unit')):
            raise RequirementBindingError('requirement_binding_mismatch', f'{check.check_id}: quantity/unit differs from source')
        if any(actual.get(key, 0) != expected.get(key, 0) for key in ('tolerance_minus', 'tolerance_plus')) or (
                actual.get('tolerance_source_refs', []) != expected.get('tolerance_source_refs', [])):
            raise RequirementBindingError('requirement_tolerance_unbound', f'{check.check_id}: engineering tolerance lacks source')
        from app.contracts.acceptance_v2 import MeasurementScopeV2
        if check.scope != MeasurementScopeV2.model_validate(record['scope']):
            raise RequirementBindingError('requirement_binding_mismatch', f'{check.check_id}: measurement scope differs from its verified property')
        if (check.hole_group.model_dump(mode='json') if check.hole_group else None) != record.get('hole_group'):
            raise RequirementBindingError('requirement_binding_mismatch', f'{check.check_id}: hole group differs from its counted source phrase')
        if check.kind == 'wall_thickness' and check.scope.wall_mode not in {'continuous_normal', 'side_walls', 'cavity_floor'}:
            raise RequirementBindingError('requirement_binding_mismatch', 'whole wall requirement cannot be replaced by local coverage')
        covered.add(record['requirement_id'])
        bindings.append({**record, 'check_ids': [check.check_id], 'status': 'bound'})
    if covered != set(records):
        raise RequirementBindingError('requirement_binding_mismatch', 'coverage missing: ' + ','.join(sorted(set(records) - covered)))
    return bindings
