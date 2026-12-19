"""Controlled provider proposals; real admission, native execution and evidence.

Saved acceptance replies replay the production incidents. The other cases are
independently checked geometric fixtures, not claims about live model quality.
"""
from copy import deepcopy
import json
from pathlib import Path

from app.agent.durable_planner import DurableAgentPlanner
from app.agent.planner import Planner
from app.contracts.acceptance_v2 import AcceptanceContractV2
from app.domain.requirement_basis import RequirementBasisV1
from app.freecad.contracts import FreeCADOperationPlan
from app.freecad.operation_generator import FreeCADOperationGenerationResult
from app.freecad.operation_identity import scope_plan_to_base
from app.validation.requirement_binding import require_bound_sources
from tests.constraint_incident import IncidentRequirements, fixture_provenance
from tests.test_freecad_agent_tools import ProviderTurns, call


RECEIPTS = json.loads((Path(__file__).parent/'fixtures/intake_1030_receipts.json').read_text())['tasks']


def intake_case(name):
    if name in {'fdm', 'context'}:
        saved = RECEIPTS[0 if name == 'fdm' else 1]
        return saved['objective'], RequirementBasisV1.model_validate(saved['requirement_basis'])
    objective = {'motor_bracket': '设计一个 NEMA 17 步进电机安装支架，采用6061铝合金，厚度5 mm，底部需要四个固定孔，增加加强筋，适合 CNC 加工。底座孔距60×40 mm，轴心距底座安装面35 mm，最小立铣刀直径6 mm。',
        'draped_vase': '我想打印一个方口空心花器，筒身有布料垂落的纵向褶皱，外摆下缘自然分开。方口内宽60 mm，高度160 mm，内腔封底。',
        'diameter':'生成圆柱体几何模型。圆柱体直径为40 mm，圆柱体高度为25 mm。',
        'annular':'Create three joined coaxial annular segments with diameters 24, 16, 30 mm and '
            'successive heights 7, 11, 5 mm, and one centered 6 mm axial through bore.',
        'radius':'生成圆柱体几何模型。圆柱体半径为20 mm，圆柱体高度为25 mm。',
        'source_context':'The dimensions below describe this model. Evaluate geometry only.\n'
            'cylinder radius 20 mm, height 25 mm. Manufacturing performance is not certified. '
            'Preserve all specified numeric dimensions.',
        'source_units':'All linear dimensions and coordinates below are in source design units: '
            '1 source unit = 50 mm. Angles are in degrees.\ncylinder radius 0.4 units, height 0.5 units',
        'source_units_split':'cylinder. 1 design unit = 50 mm.',
        'source_global':'All dimensions are in cm.\ncylinder radius 2, height 2.5. Manufacturing performance is not certified.',
        'source_global_split':'cylinder. units: cm.',
        'source_global_reverse':'cylinder radius 2, height 2.5',
        'source_design_global':'All linear dimensions and coordinates below are in source design units: '
            '1 source unit = 50 mm. Angles are in degrees.\ncylinder radius 0.4, height 0.5',
        'passage':'板40×30×12mm，孔径6mm，孔须打通。',
        'cube':'构建一个十厘米的正方体', 'cube_rectangular':'构建一个十厘米的正方体',
        'cube_split':'构建一个正方体', 'chinese_box':'长方体长100mm宽二十厘米高三十厘米',
        'sphere_bounds':'球体长40mm宽40mm高40mm', 'cylinder_bounds':'圆柱体长40mm宽40mm厚25mm',
        'wall':'盒体外壁厚度：3 mm', 'floor':'盒体底板厚度：3 mm'}[name]
    basis = RequirementBasisV1(target=objective, dimensions=('边长两点五厘米' if name == 'cube_split' else
        'radius 0.4 units, height 0.5 units' if name == 'source_units_split' else
        'radius 2, height 2.5' if name == 'source_global_split' else
        'All dimensions are in cm.' if name == 'source_global_reverse' else objective), source_kind='user_specification',
        source_reference='用户指定的设计尺寸', design_scope='geometry')
    return objective, basis


class RecordedContractPlanner(Planner):
    """Replay the full v2 proposal with the source format used to record it."""

    async def plan_new(self, messages, *, requirement_sources, **kwargs):
        # The recorded tool included its checks. Keep all source quotes, units
        # and scope, without adding the later compact-tool routing field.
        sources = [{k: v for k, v in source.items() if k != 'acceptance_domain'}
                   for source in requirement_sources]
        return await super().plan_new(messages, requirement_sources=sources, **kwargs)


class IntakeSemanticsRequirements(IncidentRequirements):
    def __init__(self, name, question=None, *, inspect_fillet=False):
        # Receipts and explicit, independently supplied measurement contracts
        # exercise the full proposal. New solid requests use the current tool.
        super().__init__(planner=RecordedContractPlanner() if name in {'fdm', 'context', 'annular'} else None)
        self.name = name
        self.provider = None
        self.question = question
        self.inspect_fillet = inspect_fillet

    def compose_freecad_generation(self, *args, **kwargs):
        if self.inspect_fillet:
            return DurableAgentPlanner.compose_freecad_generation(self, *args, **kwargs)
        return super().compose_freecad_generation(*args, **kwargs)

    async def requirements_generation(self, objective, **kwargs):
        if self.question and not any(s['source_input_id'] == 'answer-1' for s in kwargs['requirement_sources']):
            turns = [[call('ask_design_question', {'question': self.question})]]
            if self.name == 'motor_bracket':
                turns.insert(0, [call('lookup_standard_part', {'designation':'NEMA 17'})])
            self.planner._client = ProviderTurns(*turns)
            return await DurableAgentPlanner.requirements_generation(self, objective, **kwargs)
        source = kwargs['requirement_sources'][0]
        part_type = 'assembly' if self.name == 'motor_bracket' else 'custom' if self.name == 'draped_vase' else 'bracket'
        proposal = None
        if self.name in {'fdm','context'}:
            saved = RECEIPTS[0 if self.name == 'fdm' else 1]
            proposal = deepcopy(saved['calls'][-1]['acceptance'])
        elif self.name=='annular':
            from tests.e2e.annular_segment_contract import fixtures
            proposal=fixtures()[0]['contract']
            proposal['objective']=objective
            quote = next(s['text'] for s in kwargs['requirement_sources'] if s['source_input_id'] == 'objective')
            for check in proposal['checks']:check['source_quote']=quote
            for kind,value,unit in [('hole_diameter',6.,'mm'),('hole_through',1.,'count')]:
                proposal['checks'].append({'check_id':kind,'kind':kind,'binding_ref':'objective',
                    'source_quote':quote,'description':kind,'comparison':{'op':'eq','value':value,'unit':unit},
                    'scope':{'axis':[0,0,1]}})
        elif source['execution_scope'] != 'cad_geometry' or source['acceptance_domain'] != 'solid':
            extracted = require_bound_sources(objective, requirement_sources=kwargs.get('requirement_sources'))
            proposal = AcceptanceContractV2.model_validate({'objective':objective, 'checks':[
                {'check_id':r['requirement_id'],'binding_ref':r['requirement_id'], 'kind':r['kind'],
                 'source_kind':r['source_kind'], 'source_quote':r['source_quote'],'description':r['property'],
                 'comparison':r['comparison'], 'scope':r['scope']} for r in extracted['requirements']]}).model_dump(mode='json')
        fields = {'description': objective, 'part_type': part_type, 'dimensions': {}, 'features': []}
        if proposal is not None:
            fields.update(constraints=[], design_brief={'intent_summary': objective,
                'artifact_type': 'custom', 'acceptance': proposal})
        self.provider = ProviderTurns([call('submit_cad_plan', fields)])
        self.planner._client = self.provider
        return await DurableAgentPlanner.requirements_generation(self, objective, **kwargs)

    async def requirements_modification(self, existing_code, objective, **kwargs):
        assert self.name == 'draped_vase' and 'FrontFolds' in existing_code
        checks = [{'check_id':kind, 'binding_ref':'objective', 'source_quote':quote, 'description':quote,
                   'kind':kind, 'comparison':{'op':'eq', 'value':value, 'unit':unit}}
                  for kind,quote,value,unit in [('square_mouth_width','60 mm 方口',60,'mm'), ('sealed_cavity','封底',1,'count')]]
        self.provider = ProviderTurns([call('submit_modification_plan', {'description':objective,
            'modification_type':'local_edit', 'new_features':['正面褶皱收拢，左下摆打开'],
            'acceptance':{'schema_version':'engineering-acceptance.v2','objective':objective,'checks':checks}})])
        self.planner._client = self.provider
        return await super().requirements_modification(existing_code, objective, **kwargs)


class IntakeSemanticsOperations:
    def __init__(self, name, valid=True, *, inspect_fillet=False):
        self.name, self.valid, self.calls = name, valid, 0
        self.inspect_fillet = inspect_fillet
        self.repairs = 0

    async def generate(self, **kwargs):
        self.calls += 1
        operations = []
        def add(action, **args):
            operations.append({'op_id':'op-'+str(len(operations)), 'action':action, 'args':args})
        add('sketch.create', name='Base')
        target = 'Body'
        checkpoint = self.inspect_fillet and not kwargs.get('base_state')
        if self.inspect_fillet and kwargs.get('base_state'):
            operations.clear()
            target = 'Bracket'
        elif self.name == 'draped_vase' and kwargs.get('base_state'):
            operations.clear()
            target = 'Vase'
            add('property.set', object='FrontFolds', property='Spread', value=0)
            add('property.set', object='LeftHem', property='Opening', value=6)
        elif self.name in {'motor_bracket', 'draped_vase'}:
            operations.clear()
            motor = self.name == 'motor_bracket'
            target = 'Bracket' if motor else 'Vase'
            fixture = 'bracket.FCMacro' if motor else 'draped_vase.FCMacro'
            source = (Path(__file__).parent / 'fixtures/native_use_cases' / fixture).read_text()
            if motor:
                source = f'corner_radius = {2 if checkpoint else 4}\n' + source
                if not self.valid:
                    source = source.replace('(92, 58, 5)', '(92, 58, 6)')
            elif not self.valid:
                source += "\ndocument.recompute()\nleak=document.addObject('Part::Feature','PiercedVase')\n"
                source += "leak.Shape=document.getObject('Vase').Shape.cut(Part.makeCylinder(1,6,App.Vector(0,0,-1)))"
                target = 'PiercedVase'
            add('api.execute', source=source, environment='headless', modules=['Part'])
        elif self.name=='annular':
            operations.clear()
            add('api.execute',source="body=document.addObject('PartDesign::Body','Body')\n"
                "feature=body.newObject('PartDesign::Feature','Segments')\n"
                "shape=Part.makeCylinder(12,7).fuse(Part.makeCylinder("
                f"{8 if self.valid else 9},11,App.Vector(0,0,7))).fuse(Part.makeCylinder(15,5,App.Vector(0,0,18)))\n"
                "feature.Shape=shape.cut(Part.makeCylinder(3,23)).removeSplitter()\nbody.Tip=feature\n")
        elif self.name in {'sphere_bounds', 'cylinder_bounds'}:
            shape = ('Part.makeSphere(20)' if self.name == 'sphere_bounds' else 'Part.makeCylinder(20,25)') if self.valid else (
                'Part.makeBox(40,40,40)' if self.name == 'sphere_bounds' else 'Part.makeBox(40,40,25)')
            operations.clear()
            add('api.execute', source="body=document.addObject('PartDesign::Body','Body')\n"
                "feature=body.newObject('PartDesign::Feature','Primitive')\n"
                f"feature.Shape={shape}\nbody.Tip=feature\n")
        elif self.name in {'cube', 'cube_split', 'cube_rectangular', 'chinese_box'}:
            length, width, height = ((25, 25, 25) if self.name == 'cube_split' else
                                    (100, 200, 300) if self.name == 'chinese_box' else (100, 100, 100))
            if not self.valid:
                if self.name == 'cube_rectangular':
                    width = 50
                elif self.name == 'chinese_box':
                    length += 1
                else:
                    length, width, height = length+1, width+1, height+1
            add('sketch.add_profile', sketch='Base', geometry={'kind':'rectangle', 'corner':{'x':0,'y':0},
                'width_mm':length, 'height_mm':width})
            add('feature.pad', name='Pad', profile='Base', length_mm=height)
        elif self.name in {'diameter','radius','source_context','source_units','source_units_split',
                           'source_global','source_global_split','source_global_reverse','source_design_global'}:
            add('sketch.add_profile', sketch='Base', geometry={'kind':'circle', 'center':{'x':0,'y':0},
                'radius_mm':20 if self.valid else 21})
            add('feature.pad', name='Pad', profile='Base', length_mm=25)
        elif self.name == 'passage':
            add('sketch.add_profile', sketch='Base', geometry={'kind':'rectangle', 'corner':{'x':0,'y':0},
                'width_mm':40, 'height_mm':30})
            add('feature.pad', name='Pad', profile='Base', length_mm=12)
            add('sketch.create', name='Bore', offset_mm=12)
            add('sketch.add_profile', sketch='Bore', geometry={'kind':'circle',
                'center':{'x':20,'y':15}, 'radius_mm':3})
            add('feature.pocket', name='BoreCut', profile='Bore', length_mm=12 if self.valid else 6)
        else:
            height = 3 if self.name == 'wall' and not self.valid else 35
            add('sketch.add_profile', sketch='Base', geometry={'kind':'rectangle', 'corner':{'x':0,'y':0},
                'width_mm':90 if self.valid or self.name in {'wall','floor'} else 89, 'height_mm':60})
            add('feature.pad', name='Pad', profile='Base', length_mm=height)
            if self.name in {'fdm','wall','floor'}:
                wall = 1 if self.name == 'wall' and not self.valid else 3
                floor = 1 if not self.valid else 3
                add('sketch.create', name='Cavity', offset_mm=height)
                add('sketch.add_profile', sketch='Cavity', geometry={'kind':'rectangle',
                    'corner':{'x':wall,'y':wall},'width_mm':90-2*wall,'height_mm':60-2*wall})
                add('feature.pocket', name='CavityCut', profile='Cavity', length_mm=height-floor)
        add('document.export', objects=[target], formats=['fcstd','step','stl'])
        plan = FreeCADOperationPlan.model_validate({'operations':operations, 'execution_mode':'checkpoint' if checkpoint else 'final'})
        if kwargs.get('base_state'):
            plan = scope_plan_to_base(plan, kwargs['base_state'])
        source = plan.model_dump_json()
        return FreeCADOperationGenerationResult(operation_plan=plan, source_code=source,
            generator_kind='controlled-intake-semantics', provenance=fixture_provenance(source))

    async def repair(self, *, failure, base_state, **kwargs):
        assert self.inspect_fillet and failure['error_code'] == 'dfm_validation_failed'
        assert 'cnc_min_fillet' in failure['error_message'] and base_state
        self.repairs += 1
        edit = (Path(__file__).parent / 'fixtures/native_use_cases/bracket_fillet_edit.FCMacro').read_text()
        operations = [{'op_id':'edit-radius', 'action':'api.execute', 'args':{'source':edit, 'modules':['Part']}},
                      {'op_id':'export-edit', 'action':'document.export', 'args':{'objects':['Bracket'], 'formats':['fcstd','step','stl']}}]
        plan = scope_plan_to_base(FreeCADOperationPlan.model_validate({'operations':operations}), base_state)
        source = plan.model_dump_json()
        return FreeCADOperationGenerationResult(operation_plan=plan, source_code=source,
            generator_kind='controlled-fillet-edit', provenance=fixture_provenance(source))


def reviewed_bracket_provider(service):
    """Current protocol fixture with independent numeric targets and a controlled
    visual response. All CAD probes, DFM, artifact and release work stay real.
    """
    from app.validation.durable_visual import DurableVisualValidator, VisualJudgment

    active, inspections = [], []
    for kind, value, source_id, quote in (
        ('mounting_plate_gauge', 5, 't1', '厚度5 mm'),
        ('base_mount_hole_count', 4, 't1', '底部需要四个固定孔'),
        ('motor_axis_height', 35, 't2', '轴心距底座安装面35 mm'),
        ('base_pitch_short', 40, 't2', '底座孔距60×40 mm'),
        ('base_pitch_long', 60, 't2', '底座孔距60×40 mm'),
    ):
        unit = 'count' if kind == 'base_mount_hole_count' else 'mm'
        ref = dict(id=kind, source_id=source_id, quote=quote, condition=quote)
        active.append(dict(**ref, part_id='bracket', feature_id=kind,
                           values_mm={kind: value} if unit == 'mm' else {}))
        inspections.append(dict(**ref, evidence='geometry', measurements=[
            dict(kind=kind, comparison=dict(op='eq', value=value, unit=unit))]))
    ref = dict(id='stiffening', source_id='t1', quote='增加加强筋', condition='增加加强筋')
    active.append(dict(**ref, part_id='bracket', feature_id='rib'))
    inspections.append(dict(**ref, evidence='visible'))
    design = dict(description='NEMA 17 电机支架，带加强筋', part_type='assembly',
                  manufacturing_profile=dict(process='cnc', material='6061', min_end_mill_diameter_mm=6,
                                             nozzle_diameter_mm=None, layer_height_mm=None, build_volume_mm=[]),
                  active=active)
    service.provider = ProviderTurns(
        [call('lookup_standard_part', dict(designation='NEMA 17'))],
        [call('ask_design_question', dict(question=service.question))],
        [call('submit_inspection', dict(obligations=inspections))],
        [call('submit_design', design)],
        [call('review_design', dict(decision='agree', explanation='已核对原话、补充尺寸及加工参数',
                                    coverage={row['id']: [row['id']] for row in active}))])
    service.planner._client = service.provider

    class ControlledReview(DurableVisualValidator):
        async def judge(self, *, design_brief, render_paths, **kwargs):
            assert len(render_paths) == 4 and all(p.is_file() for p in render_paths)
            evidence = design_brief['verified_geometry']['evidence']
            assert len(evidence) == 5 and all(row['outcome'] == 'passed' for row in evidence)
            return VisualJudgment(is_match=True, confidence=.95,
                coverage={item['id']: 'passed' for item in active}), fixture_provenance('controlled-render-review')

    return ControlledReview()
