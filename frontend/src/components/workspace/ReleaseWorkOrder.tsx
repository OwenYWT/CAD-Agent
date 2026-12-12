import type { DeliveryFormat, PurchaseField, WorkOrderSpec } from '../../types/release';
import type { ReleaseDraft } from '../../adapters/releaseWorkOrder';

const labels = {part_number:'料号', material:'材料', finish:'表面处理', stock:'毛坯规格及尺寸'} as const;
const formats: DeliveryFormat[] = ['fcstd','step','stl','bom_json','bom_csv','pdf'];

export function WorkOrderFields({spec,onChange,locked=false}:{spec:WorkOrderSpec;onChange:(s:WorkOrderSpec)=>void;locked?:boolean}) {
  const set=(patch:Partial<WorkOrderSpec>)=>onChange({...spec,...patch});
  return <fieldset className="space-y-2 type-caption" disabled={locked}>
    <label>工单标识<input required value={spec.work_order} maxLength={500} onChange={e=>set({work_order:e.target.value})}/></label>
    <label>CAD 和图纸文件名（不含扩展名）<input required pattern="[A-Za-z0-9][A-Za-z0-9_\-]{0,79}" value={spec.filename_stem} onChange={e=>set({filename_stem:e.target.value})}/></label>
    <fieldset><legend>必需文件</legend>{formats.map(f=><label key={f}><input type="checkbox" checked={spec.required_formats.includes(f)}
      onChange={e=>set({required_formats:e.target.checked?[...spec.required_formats,f]:spec.required_formats.filter(v=>v!==f)})}/>{f.toUpperCase()} </label>)}</fieldset>
    <fieldset><legend>必需采购属性</legend>{(Object.keys(labels) as PurchaseField[]).map(k=><label key={k}><input type="checkbox" checked={spec.required_fields.includes(k)}
      onChange={e=>set({required_fields:e.target.checked?[...spec.required_fields,k]:spec.required_fields.filter(v=>v!==k)})}/>{labels[k]} </label>)}</fieldset>
  </fieldset>;
}

export function ReleaseWorkOrder({draft,onChange,revision,components,locked=false}:{draft:ReleaseDraft;components:string[];onChange:(v:ReleaseDraft)=>void;revision:string;locked?:boolean}) {
  const set=(patch:Partial<ReleaseDraft>)=>onChange({...draft,reviewed:false,...patch});
  const spec={work_order:draft.workOrder, filename_stem:draft.stem, required_formats:draft.formats,required_fields:Object.keys(draft.fields) as PurchaseField[]};
  return <fieldset className="space-y-2 type-caption"><legend>单零件交付工单</legend>
    <WorkOrderFields spec={spec} locked={locked} onChange={v=>set({workOrder:v.work_order,stem:v.filename_stem,formats:v.required_formats,
      fields:Object.fromEntries(v.required_fields.map(k=>[k,draft.fields[k] || '']))})}/>
    {spec.required_fields.map(k=><label key={k}>{labels[k]}值<input required value={draft.fields[k]} maxLength={500}
      onChange={e=>set({fields:{...draft.fields,[k]:e.target.value}})}/></label>)}
    <label>工单及属性依据<input required maxLength={500} value={draft.source} onChange={e=>set({source:e.target.value})}/></label>
    <label>复核记录<input required maxLength={500} value={draft.note} onChange={e=>set({note:e.target.value})}/></label>
    {draft.formats.includes('pdf') && <fieldset><legend>人工图纸</legend>
      <input type="file" aria-label="已复核 PDF" accept="application/pdf,.pdf" required onChange={e=>set({file:e.target.files?.[0] || null})}/>
      <label>图纸来源<input required maxLength={500} value={draft.drawingSource} onChange={e=>set({drawingSource:e.target.value})}/></label>
      <label>尺寸复核依据及结果<input required maxLength={500} value={draft.dimensionReview} onChange={e=>set({dimensionReview:e.target.value})}/></label></fieldset>}
    <label><input type="checkbox" required checked={draft.reviewed} onChange={e=>set({reviewed:e.target.checked})}/>已对照修订 {revision.slice(0,8)} 核对上述内容及发布范围（{components.join("、") || "全部最终实体"}）</label>
  </fieldset>;
}
