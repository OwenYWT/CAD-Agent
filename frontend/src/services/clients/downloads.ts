import { authFetch } from "../../auth";
import { API_BASE } from "./http";

export function fetchArtifact(url: string, signal?: AbortSignal): Promise<Response> {
  const external = /^https?:\/\//.test(url);
  const target = external ? url : `${API_BASE}${url}`;
  // S3-compatible presigned URLs already carry short-lived authorization in
  // their query string. Sending the WordsWave bearer token to that host both
  // leaks credentials and can invalidate the object-store signature.
  return external ? fetch(target, { signal }) : authFetch(target, { signal });
}

export async function downloadEngineeringArtifact(url: string, filename: string,
  options: {signal?:AbortSignal; current?:()=>boolean; binaryModel?:boolean} = {}): Promise<void> {
  const {signal, current, binaryModel} = options;
  const response = await fetchArtifact(url, signal);
  if (!response.ok) throw new Error(`文件下载失败（HTTP ${response.status}）`);
  const file = await response.blob();
  if (!file.size || response.status === 206 ||
      (binaryModel && /text\/html|application\/(?:problem\+)?json/i.test(file.type))) {
    throw new Error("下载内容为空或格式异常");
  }
  signal?.throwIfAborted();
  if (current && !current()) throw new DOMException("下载目标已变化","AbortError");
  const objectUrl = URL.createObjectURL(file);
  const anchor = document.createElement("a");
  anchor.href = objectUrl;
  anchor.download = filename;
  anchor.click();
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 0);
}
