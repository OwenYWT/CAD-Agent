"""Immutable design inputs and decisions. No natural language parsing here."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

Text = Annotated[str, Field(min_length=1, pattern=r'\S')]
Key = Annotated[str, Field(pattern=r'^[a-z0-9][a-z0-9_-]{0,95}$')]


class Record(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, allow_inf_nan=False)


class Input(Record):
    id: Key
    role: Literal['user', 'answer', 'basis', 'edit']
    text: Text
    question: str | None = None
    field: str | None = None


class Requirement(Record):
    id: Key
    part_id: Text
    feature_id: Text
    condition: Text
    source_id: Key
    quote: Text
    values_mm: dict[str, float] = Field(default_factory=dict, description=(
        'Only dimensions required by the cited inputs, including resolved edits and unit conversions. '
        'Omit dimensions chosen to implement a function.'))


class DesignChoices(Record):
    """Construction context for modeling, kept outside the versioned acceptance targets."""
    dimensions: dict[str, float] = Field(default_factory=dict, description=(
        'Working dimensions in mm, including sizes chosen by the designer.'))
    strategy: str = ''
    assumptions: tuple[Text, ...] = Field(default=(), description=(
        'Explain discretionary choices, defaults and their rationale here.'))


class ReviewIssue(Record):
    """References belong to the drafts being audited, never to the next approved revision."""
    requirement_ids: tuple[Key, ...] = ()
    obligation_ids: tuple[Key, ...] = ()
    problem: Text
    evidence_needed: Text


class ReviewRound(Record):
    revision: int = Field(ge=1)
    decision: Literal['reconsider_inspection', 'reconsider_design', 'reconsider_attribution']
    explanation: Text
    issues: tuple[ReviewIssue, ...] = ()
    proposal_version: Literal['proposal.v1', 'proposal.v2']
    proposal_digest: str = Field(pattern=r'^[0-9a-f]{64}$')


class EvidenceTarget(Record):
    evidence: Literal['geometry', 'solid_count', 'visible', 'drawing', 'file', 'unverified']
    condition: Text
    source_id: Key
    quote: Text
    drawing_keys: tuple[str, ...] = ()
    formats: tuple[str, ...] = ()
    tolerance_quotes: tuple[dict[Key, Text], ...] = ()


def validate_coverage(active, obligations, coverage):
    if set(coverage) != set(active) or not all(coverage.values()):
        missing = sorted(key for key in active if not coverage.get(key))
        extra = sorted(coverage.keys() - active.keys())
        raise ValueError(f'Coverage needs every active ID with a non-empty list. Missing: {missing}. Extra: {extra}')
    if {key for row in coverage.values() for key in row} != set(obligations):
        raise ValueError(f'Coverage lists must refer to all and only these obligation IDs: {sorted(obligations)}')
    for key, row in active.items():
        if row.values_mm and all(obligations[ref].evidence not in {'geometry', 'drawing', 'unverified'}
                                 for ref in coverage[key]):
            raise ValueError('Numeric dimensions need measurements or an explicit verification limit')


DrawingPurpose = Literal['linework', 'cut_profile']


class DesignState(Record):
    schema_version: Literal['design-state.v1'] = 'design-state.v1'
    base_revision_id: str
    inputs: tuple[Input, ...] = Field(min_length=1)
    output_formats: tuple[str, ...] = ()
    concept_only: bool = False
    active: tuple[Requirement, ...] = Field(min_length=1)
    retired: tuple[Requirement, ...] = ()
    # One or more independent verification obligations per current requirement.
    coverage: dict[str, tuple[str, ...]]
    obligations: dict[Key, EvidenceTarget]
    drawing_dimensions: dict[str, float] = Field(default_factory=dict)
    drawing_checks: tuple[str, ...] = ()
    drawing_purpose: DrawingPurpose | None = None

    @model_serializer(mode="wrap")
    def preserve_prior_state(self, handler):
        state = handler(self)
        if self.drawing_purpose is None:
            state.pop("drawing_purpose", None)
        return state

    @model_validator(mode='after')
    def validate_references(self):
        if self.drawing_purpose is not None and (
                (self.drawing_purpose == "cut_profile") != ("cut_profile" in self.drawing_checks)
                or not set(self.output_formats) <= {"dxf", "svg"}):
            raise ValueError("Inconsistent drawing purpose and frozen checks")
        sources = {s.id: s.text for s in self.inputs}
        ids = {item.id for item in self.active}
        if len(sources) != len(self.inputs) or len(ids) != len(self.active):
            raise ValueError('Duplicate source or active requirement ID')
        for row in (*self.active, *self.retired):
            if row.quote not in sources.get(row.source_id, ''):
                raise ValueError(f'{row.id}: cite a verbatim quote from its own input')
        validate_coverage({item.id: item for item in self.active}, self.obligations, self.coverage)
        for item in self.obligations.values():
            for refs in item.tolerance_quotes:
                if any(quote not in sources.get(key, '') for key, quote in refs.items()):
                    raise ValueError('Unbound tolerance source')
            if item.quote not in sources.get(item.source_id, ''):
                raise ValueError('Unbound inspection source')
        return self


def confirmed_design_answers(events):
    answers = []
    # Only pair design questions with their accepted replies. A subsequent
    # plan approval note must never become a design constraint.
    question = None
    for event_type, event in events:
        if event_type == 'agent.requirements.question':
            question = event
        elif event_type == 'workflow.confirmed' and question is not None:
            answers.append({'question': question['question'], 'answer': event['note'].strip(),
                            **({'part_references': question['part_references']} if question.get('part_references') else {})})
            question = None
    return answers
