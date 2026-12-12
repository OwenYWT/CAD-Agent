import type { CloudDocument } from '../types/document';
import type { DeliveryFormat, PurchaseField, WorkOrderInput, WorkOrderSpec } from '../types/release';

export interface ReleaseDraft {
  workOrder:string; stem:string; formats:DeliveryFormat[]; fields:Partial<Record<PurchaseField,string>>;
  source:string; note:string; file:File|null; drawingSource:string; dimensionReview:string; reviewed:boolean;
}
export const newWorkOrder = ():WorkOrderSpec => ({work_order:'',filename_stem:'',required_formats:['fcstd','step'],required_fields:[]});

export const newReleaseDraft = (spec:WorkOrderSpec = newWorkOrder()):ReleaseDraft => ({
  workOrder:spec.work_order,stem:spec.filename_stem,formats:spec.required_formats,fields:Object.fromEntries(spec.required_fields.map(k=>[k,''])),source:'',note:'',file:null,drawingSource:'',dimensionReview:'',reviewed:false,
});

export async function toWorkOrder(doc:CloudDocument,draft:ReleaseDraft,components:string[]):Promise<WorkOrderInput> {
  if (!doc.fcstd || !draft.reviewed) throw new Error('请对照当前修订复核工单');
  const checklist = {work_order:draft.workOrder,filename_stem:draft.stem,reviewed_revision_id:doc.head_revision_id,
    reviewed_component_names:components,reviewed_fcstd_sha256:doc.fcstd.sha256,required_formats:draft.formats,required_fields:Object.keys(draft.fields) as PurchaseField[],
    fields:draft.fields,source:draft.source,review_note:draft.note};
  if (!draft.formats.includes('pdf')) return {checklist};
  const file=draft.file;
  if (!file || file.size>2*1024*1024) throw new Error('请提供 2 MiB 以内的已复核 PDF');
  const encoded=await new Promise<string>((resolve,reject)=>{
    const reader=new FileReader();reader.onload=()=>resolve(String(reader.result).split(',')[1]);
    reader.onerror=()=>reject(new Error('图纸读取失败'));reader.readAsDataURL(file);
  });
  return {checklist,drawing:{filename:file.name,source:draft.drawingSource,dimension_review:draft.dimensionReview,content_base64:encoded}};
}
