"""User supplied design basis, never a claim of verified physical fit."""
import re
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator, model_serializer


_REMOVE = r'取消|删除|删掉|移除|去掉|remove|delete'
_ITEM = (r'二维(?:平面图)?|三维|(?:总|[一二三四五六七八九\d]+层)?平面图|户型图|三视图|2d|3d|dxf|svg|stl|step|floor\s*plan|'
         r'门窗|门洞|开门弧线|门弧|门|窗户?|房间名称?|房名|尺寸标注|标注尺寸')
_OMITTED = re.compile(
    rf'(?:{_REMOVE}|不要|无需|不再?需要|不含|排除|禁止|不再?(?=生成|输出|绘制|导出|画|做|要)|\b(?:no|not|without|exclude)\b)'
    r'\s*(?:生成|输出|绘制|导出|画|做|要|generate|export|draw|output)?\s*(?:任何|所有的?|一个|一张|建筑|cad\s*)?'
    rf'(?:{_ITEM})(?:\s*(?:和|及|与|、|以及|and)\s*(?:{_ITEM}))*', re.I)
_PRESERVE = re.compile(rf'(?:不(?:要|能|得|可|允许)?|禁止|勿|\bnot\b)\s*(?:{_REMOVE})', re.I)


_BLOCKING_CONFIRMATION_MARKERS = (
    "必须确认",
    "无法安全默认",
    "无法继续",
    "无法生成",
    "必须先确认",
)


def blocking_design_question(questions, *, needs_answer=False) -> str | None:
    for question in questions:
        if not isinstance(question, str) or not any(tag in question for tag in _BLOCKING_CONFIRMATION_MARKERS):
            continue
        # A request to approve the plan itself takes no design input.
        if needs_answer and re.fullmatch(
            r'必须先?确认[：: ]*(?:执行|[^？?，,。；;：:]{0,25}(?:计划|验收测试|执行方案))[。！.! ]*', question.strip()
        ) and not any(token in question for token in ('是否','还是','或','无法','才能')):
            continue
        return question.strip()
    return None


def requested_features(objective: str) -> str:
    # Remove the negated item only. “不要家具的二维平面图” still requests a drawing.
    return _OMITTED.sub('', _PRESERVE.sub('保留', objective.casefold()))


def drawing_checks(objective: str) -> list[str]:
    """Bind explicit floor plan annotations to the request, independent of the proposed code."""
    objective = _PRESERVE.sub('保留', objective)
    text = requested_features(objective)
    if not re.search(r'平面图|户型图|floor\s*plan', text):
        return []
    features = {
        'door': r'门窗|门洞|门弧|开门弧线|门(?=保留|[与及和、，,。；;\s]|$)|door swing',
        'window': r'窗|window',
        'room_labels': r'房名|房间名|空间名|room (?:label|name)',
        'dimensions': r'尺寸标注|标(?:注|明).{0,6}尺寸|[和及、含带]尺寸|dimension',
    }
    selected = []
    for key,pattern in features.items():
        # A later explicit withdrawal replaces an earlier request for that annotation.
        omitted = max((m.end() for m in _OMITTED.finditer(objective)
                       if re.search(pattern, m[0]) or (key == 'door' and '门' in m[0])), default=0)
        if re.search(pattern, requested_features(objective[omitted:])):
            selected.append(key)
    return selected


def output_intent(objective: str) -> Literal['profile', 'solid'] | None:
    """An explicit output takes precedence over a reference drawing or source model."""
    positive = requested_features(objective)
    target = re.findall(
        r'(?:只要|只需|仅需|建成|转(?:换)?[为成]?|生成|创建|输出|交付|导出|制作|建立|挤出|做|画|'
        r'\b(?:generate|export|create|output|convert to|as)\b)\s*(?:一个|一张|一份|an?\s+)?\s*'
        r'(step|stl|三维|3d|二维|2d|dxf|三视图|平面图|户型图)(?!模型的|实体的|[^，,。；;\n]{0,12}的(?:二维|三视图|平面图))', positive)
    if target:
        return 'solid' if target[-1] in {'step','stl','三维','3d'} else 'profile'
    if re.search(r'(?:根据|参考|按|依据).{0,15}(?:二维|平面图|图纸|三视图).{0,20}(?:三维|3d)(?:实体|模型)', positive):
        return 'solid'
    if re.search(
        r'二维|平面图|户型图|三视图|floor\s*plan|(?<![a-z0-9])(?:dxf|svg|2d)(?![a-z0-9])|(?:^|[ _])profile(?:$|[ _])',
        positive) or all(view in positive for view in ('俯视图', '正视图', '侧视图')):
        return 'profile'
    if re.search(r'三维|(?<![a-z0-9])(?:3d|step|stl)(?![a-z0-9])', positive):
        return 'solid'
    return None


def has_2d_output_intent(objective: str) -> bool:
    return output_intent(objective) == 'profile'


def generation_formats(formats, objective, clarifications=()):
    """Resolve only the automatic defaults. Explicit format selections remain authoritative."""
    if set(formats) != {'step', 'stl'} and not (set(formats) == {'dxf'} and has_2d_output_intent(objective)):
        return tuple(formats)
    for text in [*(c['answer'] for c in reversed(clarifications)), objective]:
        if intent := output_intent(text):
            return ('dxf',) if intent == 'profile' else ('step', 'stl')
    return tuple(formats)


def plate_dimension_keys(dimensions) -> tuple[str, str, str] | None:
    """One complete X/Y/Z convention for both requirement binding and native compilation."""
    primary = set(dimensions) - {"hole_diameter", "fillet_radius"}
    for keys in (("length", "width", "thickness"), ("width", "height", "depth"),
                 ("width", "depth", "thickness")):
        if primary == set(keys):
            return keys
    return None


_DRAWING_SPAN = re.compile(
    r'(?:请)?(?:只|仅)?(?:把|将)?(?P<change>改为|改成|改回|恢复为|还原为|调整为?|更正为|修改|按)?\s*'
    r'(?P<subject>地块|用地|场地|户型|房屋|建筑|整体)?(?P<name>面宽|进深|南北|东西)(?:方向)?[长宽度\s]*'
    r'(?:(?P<verb>改为|改成|改回(?:到)?|恢复[为到]|还原[为到]|还是|调整[为至到]|增至|减至)|为|是|至|[:：=])?\s*'
    r'(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>毫米|厘米|米|mm|cm|m)[长宽]?', re.I)
_UNIT_MM = {'毫米': 1, 'mm': 1, '厘米': 10, 'cm': 10, '米': 1000, 'm': 1000}


def stated_drawing_spans(text: str) -> dict[str, float]:
    """Read only named, absolute spans in mm. Never promote room or opening dimensions."""
    spans = {}
    site_axes = ('南北', '东西')
    for sentence in re.split(r'[。；;\n]', text):
        revised = False
        scope = None
        for clause in re.split('[，,]', sentence):
            if re.search(r'以(?:原|实际)?面积为准', clause):
                for name in site_axes:
                    spans.pop(name, None)
                scope = 'site'
                continue
            match = _DRAWING_SPAN.fullmatch(clause.strip())
            if not match:
                # Unrecognized subjects (including rooms) cannot declare the building envelope.
                scope = ('site' if re.search(r'地块|用地|场地|总平面图', clause) else
                         'floor' if re.search(r'户型|平面图|房屋|建筑整体', clause) else 'unknown')
                if re.search(r'改|恢复|还原|还是|调整|增至|减至|换成|变为|更正', clause):
                    for name in re.findall(r'面宽|进深|南北|东西', clause):
                        spans.pop(name, None)
                continue
            name = match['name']
            if match['subject']:
                scope = 'site' if match['subject'] in ('地块', '用地', '场地') else 'floor'
            if scope and scope != ('site' if name in site_axes else 'floor'):
                continue
            revised |= bool(match['change'] or match['verb'])
            value = float(match['value']) * _UNIT_MM[match['unit'].lower()]
            if 0 < value < float('inf'):
                spans[name] = value if revised or spans.get(name, value) == value else None
    return {k: v for k, v in spans.items() if v is not None}


def _drawing_partitions(inputs: list[str]) -> dict[str, float]:
    if not any('三视图' in text or ('正视图' in text and '俯视图' in text) for text in inputs):
        return {}
    values = {}
    for text in inputs:
        if re.search(r'(?:取消|去掉|删除)(?:全部|所有|原有)?(?:隔板|隔断|分区)', text):
            values = {k: v for k, v in values.items() if k == 'length'}
        for key, label in (('length', r'(?:整体)?外形[：:\s]*(?:长(?:度)?)?'),
                           ('left', r'左(?:区|侧)?[：:\s]*净?长(?:度)?'),
                           ('right', r'右(?:区|侧)?[：:\s]*净?长(?:度)?'),
                           ('divider', r'(?:隔断|隔板)(?:厚(?:度)?)?')):
            for match in re.finditer(label + r'\s*(?:改为|改成|改回|恢复为|为|[:：])?\s*(\d+(?:\.\d+)?)\s*'
                                     r'(mm|毫米|cm|厘米|米|m)?', text, re.I):
                values[key] = float(match[1]) * _UNIT_MM[(match[2] or 'mm').lower()]
    return values


def drawing_partition_question(inputs: list[str]) -> str | None:
    """Check explicit clearance conflicts before considering a proposed simplification."""
    values = _drawing_partitions(inputs)
    if len(values) == 4:
        needed = values['left'] + values['right'] + values['divider']
        if needed > values['length'] + 1e-6:
            return (f"左右净长加隔板至少需要 {needed:g} mm，超过外长 {values['length']:g} mm。"
                    "请明确要调整的尺寸及需保留的分区。")
    return None


def check_drawing_proposal(inputs: list[str], dimensions: dict) -> None:
    """Send conflicting named dimensions back through the normal planner correction turn."""
    text = requested_features('\n'.join(inputs))

    def require_value(name, aliases, mm, *, required=False):
        present = [key for key in aliases if key in dimensions]
        if required and not present:
            raise ValueError(f"Include {name} as {aliases[0]} ({mm:g} mm).")
        for key in present:
            if abs(float(dimensions[key]) - mm) > 1e-6:
                raise ValueError(f"{key} conflicts with the latest confirmed {name} ({mm:g} mm).")

    spans = stated_drawing_spans(text)
    for name, aliases in (
            ('面宽', ('envelope_width_mm', 'envelope_width', 'overall_width_mm', 'overall_width')),
            ('进深', ('envelope_depth_mm', 'envelope_depth', 'overall_depth_mm', 'overall_depth')),
            ('南北', ('site_y', 'site_depth', 'site_depth_mm')),
            ('东西', ('site_x', 'site_width', 'site_width_mm'))):
        if name in spans:
            require_value(name, aliases, spans[name])

    # A uniform wall gauge is a user requirement only when stated globally.
    if re.search(r'平面图|户型图', text):
        gauges = re.findall(r'(?:^|[，,。；;\n、])\s*(?:所有|全部|统一|把|将)?墙(?:体)?厚(?:度)?\s*'
                            r'(?:统一为|改为|改成|改回|恢复为|为|[:：])?\s*(\d+(?:\.\d+)?)\s*(毫米|厘米|米|mm|cm|m)', text)
        if gauges:
            value, unit = gauges[-1]
            require_value('墙厚', ('wall_thickness_mm', 'wall_thickness'), float(value)*_UNIT_MM[unit], required=True)

    parts = _drawing_partitions(inputs)
    if {'left', 'right', 'divider'} <= parts.keys():
        for key, names in (('length', ('length', 'overall_length')), ('left', ('left_length',)),
                           ('right', ('right_length',)), ('divider', ('divider_thickness', 'partition_thickness'))):
            if key in parts:
                require_value(key, [alias for name in names for alias in (name, name + '_mm')],
                              parts[key], required=True)


def missing_drawing_reference(objective, basis, clarifications) -> bool:
    # Free text is never an authenticated attachment. Native imports have their own verified path.
    inputs = [objective, basis.dimensions if basis else '', *(c['answer'] for c in clarifications)]
    if not re.search(r'附件|附图|(?:见|根据|参考|按照|依据|参照|上传的).{0,8}(?:文件|图纸)|(?:图纸|文件)(?:中|里|内|上|有)', ' '.join(inputs)):
        return False
    concept = bool(basis and basis.concept_acknowledged)
    for clause in re.split(r'[，,。；;\n]', '\n'.join(inputs)):
        if re.search(r'概念|自行假设|无需复原', clause):
            if re.search(r'不(?:能|要|得|可|做|接受|允许|同意)|禁止|拒绝', clause):
                concept = False
            elif re.search(r'(?:按|仅|只|允许|可以|同意|接受|选择)(?:做|生成)?概念|无需复原|自行假设', clause):
                concept = True
    if concept:
        return False
    supplied = '\n'.join(inputs)
    if re.search(r'平面图|户型图|floor\s*plan', supplied, re.I):
        pair = r'\d+(?:\.\d+)?\s*(?:mm|cm|m|毫米|厘米|米)?\s*[x×*]\s*\d+'
        axes = set(re.findall(r'(面宽|进深|南北|东西|总长|总宽|(?<![门窗墙洞孔])长|(?<![门窗墙洞孔])宽|深)[为约度：:\s]*\d+', supplied))
        orthogonal = ({"南北", "东西"} <= axes or
                      (axes & {"宽", "面宽", "总宽"} and axes & {"长", "总长", "进深", "深"}))
        return not re.search(pair, supplied, re.I) and not orthogonal
    return not re.search(r'\d+(?:\.\d+)?\s*(?:mm|cm|m\b|毫米|厘米|米|[x×]\s*\d)', supplied, re.I)


class RequirementBasisV1(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, str_strip_whitespace=True)
    schema_version: Literal['requirement-basis.v1'] = 'requirement-basis.v1'
    target: str = Field(min_length=1, max_length=4000)
    purpose: str = Field(default='', max_length=500)
    design_scope: Literal['geometry', 'physical_fit'] = 'physical_fit'
    source_kind: Literal['none', 'user_specification', 'user_measurement', 'reference'] = 'none'
    source_reference: str = Field(default='', max_length=500)
    dimensions: str = Field(default='', max_length=1500)
    fit_notes: str = Field(default='', max_length=1000)
    preserve: str = Field(default='', max_length=1000)
    expected_linkage: str = Field(default='', max_length=1000)
    concept_acknowledged: bool = False

    @model_serializer(mode='wrap')
    def serialize_basis(self, handler):
        result = handler(self)
        for field in ('preserve', 'expected_linkage'):
            if not getattr(self, field):
                result.pop(field, None)
        return result

    @model_validator(mode='after')
    def explicit_missing_basis(self):
        if self.design_scope == 'physical_fit' and self.source_kind == 'user_specification':
            raise ValueError('实物适配需要测量或参考依据，设计尺寸不等于实物尺寸')
        if self.source_kind != 'none' and (not self.source_reference or not self.dimensions):
            raise ValueError('请提供关键尺寸及其来源说明，或明确选择概念外形')
        if self.source_kind == 'none' and not self.concept_acknowledged:
            raise ValueError('缺少尺寸依据，请补充来源或明确确认概念外形、适配未验证')
        return self

    def planning_context(self) -> str:
        return '\n'.join([
            '用户确认的工程依据（用户输入，不是独立校验证据）：',
            f'目标：{self.target}', f'用途：{self.purpose or "未确认"}',
            f'尺寸来源类型：{self.source_kind}；来源：{self.source_reference or "未提供"}',
            f'用户明确尺寸：{self.dimensions or "未提供，不得凭机型名称声称尺寸可靠"}',
            *([f'开孔与装配依据：{self.fit_notes or "未提供"}']
              if self.fit_notes or self.design_scope == 'physical_fit' else []),
            *([f'禁止变化：{self.preserve}'] if self.preserve else []),
            *([f'预期联动：{self.expected_linkage}'] if self.expected_linkage else []),
            '不得擅自替换用户明确尺寸；冲突必须请求确认。',
            ('适配未验证。缺少依据的几何只能作为概念外形，不得声称适配、配合或制造条件已验证。'
             if self.design_scope == 'physical_fit' else
             '本次为几何设计，指定尺寸是设计输入，不是实物测量。缺失或矛盾的关键尺寸需请求确认；不得声称制造条件已验证。'),
        ])
