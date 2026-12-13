"""User supplied design basis, never a claim of verified physical fit."""
import re
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator, model_serializer


_OMITTED = re.compile(r'(?:不要|取消|无需|不需要|不做|不含|排除|不(?=生成|输出|绘制|导出)|\b(?:no|not|without|exclude)\b)'
                  r'\s*(?:生成|输出|绘制|导出|画|做)?\s*(?:任何|一个|一张|建筑|cad\s*)?'
                  r'(?:二维(?:平面图)?|三维|(?:总|[一二三四五六七八九\d]+层)?平面图|户型图|三视图|2d|3d|dxf|svg|stl|step|floor\s*plan|'
                  r'门窗|门洞|开门弧线|窗户?|房间名称|房名|尺寸标注|标注尺寸)')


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
    return _OMITTED.sub('', objective.casefold())


def drawing_checks(objective: str) -> list[str]:
    """Bind explicit floor plan annotations to the request, independent of the proposed code."""
    text = requested_features(objective)
    if not re.search(r'平面图|户型图|floor\s*plan', text):
        return []
    features = {
        'door': r'门窗|门洞|门弧|开门弧线|door swing',
        'window': r'窗|window',
        'room_labels': r'房名|房间名|空间名|room (?:label|name)',
        'dimensions': r'尺寸标注|标(?:注|明).{0,6}尺寸|[和及、含带]尺寸|dimension',
    }
    selected = []
    for key,pattern in features.items():
        # A later explicit withdrawal replaces an earlier request for that annotation.
        omitted = max((m.end() for m in _OMITTED.finditer(objective) if re.search(pattern, m[0])), default=0)
        if re.search(pattern, requested_features(objective[omitted:])):
            selected.append(key)
    return selected


def output_intent(objective: str) -> Literal['profile', 'solid'] | None:
    """An explicit output takes precedence over a reference drawing or source model."""
    positive = requested_features(objective)
    target = re.findall(
        r'(?:只要|只需|仅需|建成|转(?:换)?[为成]|生成|创建|输出|交付|导出|制作|建立|挤出|'
        r'\b(?:generate|export|create|output|convert to|as)\b)\s*(?:一个|一张|一份|an?\s+)?\s*'
        r'(step|stl|三维|3d|二维|2d|dxf|三视图|平面图|户型图)(?!模型的|实体的)', positive)
    if target:
        return 'solid' if target[-1] in {'step','stl','三维','3d'} else 'profile'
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


def missing_drawing_reference(objective, basis, clarifications) -> bool:
    # Free text is never an authenticated attachment. Native imports have their own verified path.
    inputs = [objective, basis.dimensions if basis else '', *(c['answer'] for c in clarifications)]
    if not re.search(r'附件|附图|(?:见|根据|参考|按照|依据|参照|上传的).{0,8}(?:文件|图纸)|(?:图纸|文件)(?:中|里|内|上|有)', ' '.join(inputs)):
        return False
    if (basis and basis.concept_acknowledged) or any(
            re.search(r'(?:按|仅|只|允许|可以|同意|接受|选择)(?:做|生成)?概念|无需复原|自行假设', text)
            and not re.search(r'不(?:要|做|接受|允许|同意)|拒绝', text) for text in inputs):
        return False
    supplied = '\n'.join(inputs)
    if re.search(r'平面图|户型图|floor\s*plan', supplied, re.I):
        pair = r'\d+(?:\.\d+)?\s*(?:mm|cm|m|毫米|厘米|米)?\s*[x×*]\s*\d+'
        axes = r'(?:面宽|进深|南北|东西|总长|总宽|长|宽|深)[为约度：:\s]*\d+'
        return not re.search(pair, supplied, re.I) and len(re.findall(axes, supplied)) < 2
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
