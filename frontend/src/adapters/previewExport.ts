import type { DocumentViewIdentity, SemanticFeature } from "../types/document";
import type { GenerationResult } from "../types";
import type { ExportJob } from "../types/engineering";

export type RenderedFrame =
  | {kind:"native"; documentId:string; revisionId:string; featureIds:string[]; kernelNames?:string[]}
  | {kind:"stl"; url:string};

export function matchesFrame(frame:RenderedFrame|null, identity:DocumentViewIdentity|null, meshUrl?:string|null) {
  if (!frame) return false;
  return frame.kind === "native"
    ? frame.documentId === identity?.documentId && frame.revisionId === identity.viewedRevisionId
    : !!meshUrl && frame.url === meshUrl;
}

export function measuredExtents(bounds?: {min:number[];max:number[]}) {
  if (!Array.isArray(bounds?.min) || !Array.isArray(bounds.max) || bounds.min.length !== 3 ||
    bounds.max.length !== 3 || ![...bounds.min,...bounds.max].every(Number.isFinite)) return;
  const lengths = bounds.max.map((high, axis) => high - bounds.min[axis]);
  if (!lengths.every(value => Number.isFinite(value) && value >= 0) || lengths.every(value => value === 0)) return;
  return lengths.map(value => Number(value.toPrecision(6))).join(" × ") + " mm";
}

export function reviewFeatureId(frame: RenderedFrame | null, documentId: string | undefined, revision: string, name: string) {
  if (frame?.kind !== "native" || frame.documentId !== documentId || frame.revisionId !== revision) return;
  const names = frame.kernelNames;
  if (!names || names.length !== frame.featureIds.length) return;
  const index = names.indexOf(name);
  if (index === -1 || index !== names.lastIndexOf(name)) return;
  const id = frame.featureIds[index];
  return frame.featureIds.indexOf(id) === frame.featureIds.lastIndexOf(id) ? id : undefined;
}

export function linkedFeatures(features:SemanticFeature[], frame:RenderedFrame|null) {
  if (frame?.kind !== "native") return [];
  const visible = new Set(frame.featureIds);
  return features.filter(f=>f.is_valid !== false && f.label?.trim() && visible.has(f.id))
    .slice(0,4).map(({id,label,shape,is_valid}) => {
      const size = is_valid === true && frame.featureIds.indexOf(id) === frame.featureIds.lastIndexOf(id)
        ? measuredExtents(shape?.bounds_mm) : undefined;
      return size ? {id,label,size} : {id,label};
    });
}

export function quickFiles(jobs:ExportJob[], result:GenerationResult|null, identity:DocumentViewIdentity|null) {
  if (!result || result.success === false) return [];
  if (identity && (result.revision_id !== identity.viewedRevisionId || result.branch_id !== identity.documentId)) return [];
  const prefix = identity ? "/api/documents/" + identity.documentId + "/artifacts/"
    : result.request_id ? "/api/files/" + result.request_id + "/" : "";
  const files = Object.values(result.files || {});
  return jobs.flatMap(job => {
    const item = job.artifact;
    if (!item || job.status !== "available" || item.status !== "ready" ||
        !prefix || !item.url.startsWith(prefix) || !item.name) return [];
    if (!files.includes(item.url) && !(result.task_artifacts || []).some(a => a.download_url === item.url &&
      (!identity || a.revision_id === identity.viewedRevisionId))) return [];
    switch (item.format) {
      case "STEP":
      case "STL": return [item];
      case "VISUAL_RENDER": return /\.png$/i.test(item.name) ? [item] : [];
      default: return [];
    }
  });
}
