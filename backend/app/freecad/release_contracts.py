"""Public release selection and the server-frozen native packaging request."""
from typing import Annotated, Literal
from uuid import UUID, NAMESPACE_URL, uuid5
import json
from pydantic import Field, StringConstraints, model_validator,model_serializer
from app.freecad.engineering_contracts import EngineeringContract
from app.freecad.contracts import ObjectName


class ReleaseOptions(EngineeringContract):
    component_names: tuple[ObjectName, ...] = Field(default=(), max_length=1000)
    mesh_precision: Literal['coarse','medium','fine'] = 'medium'
    units: Literal['mm'] = 'mm'
    include_slice_preview: bool = False
    include_full_source: bool = False

    @property
    def selected_only(self):
        return bool(self.component_names) and not self.include_full_source

    @model_serializer(mode='wrap')
    def serialize_options(self, handler):
        result = handler(self)
        if not self.include_full_source:
            result.pop('include_full_source', None)
        if not self.include_slice_preview:
            result.pop('include_slice_preview', None)
        return result

    @model_validator(mode='after')
    def unique_scope(self):
        if len(self.component_names) != len(set(self.component_names)):
            raise ValueError('发布范围不能包含重复部件')
        return self


ReviewText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
PurchaseField = Literal['part_number', 'material', 'finish', 'stock']
DeliveryFormat = Literal['fcstd', 'step', 'stl', 'bom_json', 'bom_csv', 'pdf']
Sha256 = Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]


class WorkOrderRequirements(EngineeringContract):
    work_order: ReviewText
    filename_stem: str = Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$')
    required_formats: tuple[DeliveryFormat, ...] = Field(min_length=1, max_length=6)
    required_fields: tuple[PurchaseField, ...] = Field(max_length=4)

    @model_validator(mode='after')
    def unique_requirements(self):
        if self.filename_stem.lower() == 'bom-source':
            raise ValueError('文件名与原生 BOM 源文件重名')
        if len(set(self.required_formats)) != len(self.required_formats) or len(set(self.required_fields)) != len(self.required_fields):
            raise ValueError('交付清单包含重复项')
        return self


class DeliveryChecklist(WorkOrderRequirements):
    reviewed_revision_id: UUID
    reviewed_fcstd_sha256: Sha256
    reviewed_component_names: tuple[ObjectName, ...] = Field(max_length=1)
    fields: dict[PurchaseField, ReviewText]
    source: ReviewText
    review_note: ReviewText

    @model_validator(mode='after')
    def complete(self):
        if set(self.required_fields) != set(self.fields):
            raise ValueError('请填写并复核全部选定的采购属性')
        return self


class DrawingUpload(EngineeringContract):
    filename: ReviewText
    source: ReviewText
    dimension_review: ReviewText
    # The HTTP boundary accepts one PDF up to 2 MiB. Only its digest and
    # review metadata may enter the durable workflow.
    content_base64: str = Field(min_length=1, max_length=2796204, repr=False)


class ReviewedDrawing(EngineeringContract):
    filename: ReviewText
    source: ReviewText
    dimension_review: ReviewText
    sha256: Sha256
    size_bytes: int = Field(ge=1, le=2*1024*1024)

    def object_key(self, tenant_id, document_id, revision_id):
        return f'tenants/{tenant_id}/release-drawings/{document_id}/{revision_id}/{self.sha256}.pdf'

    @property
    def artifact_id(self):
        return str(uuid5(NAMESPACE_URL, 'release-drawing:' + self.sha256))


class ReviewedDelivery(DeliveryChecklist):
    reviewed_by: UUID
    drawing: ReviewedDrawing | None = None


class ReleaseSubmission(EngineeringContract):
    release_name:str=Field(min_length=1,max_length=120)
    expected_revision_id:UUID
    expected_state_version:int=Field(ge=0,strict=True)
    engineering_workflow_ids:tuple[UUID,...]=Field(default=(),max_length=8)
    idempotency_key:str=Field(min_length=1,max_length=120)
    options: ReleaseOptions = Field(default_factory=ReleaseOptions)
    checklist: DeliveryChecklist | None = None
    drawing: DrawingUpload | None = None

    @model_validator(mode='after')
    def valid_release(self):
        if not self.release_name.strip() or len(set(self.engineering_workflow_ids))!=len(self.engineering_workflow_ids):
            raise ValueError('发布名称不能为空，工程任务不能重复')
        if bool(self.drawing) != bool(self.checklist and 'pdf' in self.checklist.required_formats):
            raise ValueError('清单中的必需 PDF 图纸与实际附件不一致')
        if self.options.selected_only and self.engineering_workflow_ids:
            raise ValueError('仅发布选中实体时不能附加整件工程证据')
        if self.options.selected_only and self.checklist and 'fcstd' in self.checklist.required_formats:
            raise ValueError('工单要求完整 FCStd，请明确授权包含全部源模型')
        if self.checklist and self.checklist.reviewed_revision_id != self.expected_revision_id:
            raise ValueError('工单复核属于其他修订，请重新复核')
        if self.checklist and self.checklist.reviewed_component_names != self.options.component_names:
            raise ValueError('发布部件与复核范围不一致，请重新复核')
        return self


class ReleaseSource(EngineeringContract):
    document_id:UUID
    project_id:UUID
    revision_id:UUID
    state_version:int=Field(ge=0,strict=True)
    fcstd_artifact_id:UUID
    fcstd_sha256:str=Field(pattern=r'^[0-9a-f]{64}$')


class ReleaseEngineeringArtifact(EngineeringContract):
    artifact_id:UUID
    workflow_run_id:UUID
    source_revision_id:UUID
    artifact_kind:Literal['engineering_report','engineering_field','engineering_bundle','cam_program']
    package_filename:str=Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9._-]{0,239}$')
    size_bytes:int=Field(ge=1,le=128*1024*1024,strict=True)
    sha256:str=Field(pattern=r'^[0-9a-f]{64}$')


class ReleaseTask(EngineeringContract):
    kind:Literal['release_package']='release_package'
    release_name:str=Field(min_length=1,max_length=120)
    source:ReleaseSource
    engineering_artifacts:tuple[ReleaseEngineeringArtifact,...]=Field(default=(),max_length=32)
    annotations:tuple[dict,...]=Field(default=(),max_length=1000)
    options: ReleaseOptions = Field(default_factory=ReleaseOptions)
    manufacturing_profile: dict | None = None
    requirements: dict | None = None
    delivery: ReviewedDelivery | None = None

    @model_serializer(mode='wrap')
    def historical_identity(self, handler):
        payload = handler(self)
        if self.options == ReleaseOptions():
            payload.pop('options', None)
        if self.manufacturing_profile is None:
            payload.pop('manufacturing_profile', None)
        if self.requirements is None:
            payload.pop('requirements', None)
        if self.delivery is None:
            payload.pop('delivery', None)
        return payload

    @model_validator(mode='after')
    def bounded_source_evidence(self):
        if self.delivery and (self.delivery.reviewed_revision_id != self.source.revision_id or
                self.delivery.reviewed_fcstd_sha256 != self.source.fcstd_sha256 or
                self.delivery.reviewed_component_names != self.options.component_names or
                ('pdf' in self.delivery.required_formats) != bool(self.delivery.drawing)):
            raise ValueError('工单、图纸和发布来源的复核记录不一致')
        if len(json.dumps(self.annotations,ensure_ascii=False))>256*1024:
            raise ValueError('发布标注超过单次上下文预算')
        if len({a.artifact_id for a in self.engineering_artifacts})!=len(self.engineering_artifacts) or len({a.package_filename for a in self.engineering_artifacts})!=len(self.engineering_artifacts):
            raise ValueError('发布工件重复')
        if any(a.source_revision_id!=self.source.revision_id for a in self.engineering_artifacts):
            raise ValueError('发布只能包含同一修订的工程证据')
        return self


RELEASE_OUTPUTS={'engineering_report':'application/json','engineering_bundle':'application/zip',
    'release_manifest':'application/json','release_bom_json':'application/json','release_bom_csv':'text/csv',
    'release_step':'model/step','release_stl':'model/stl'}
