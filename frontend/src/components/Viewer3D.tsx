import StudioLight from "./viewer/StudioLight";
import { productFov } from "./viewer/framing";
import CameraFit from "./viewer/CameraFit";
import { Grid, OrbitControls } from "@react-three/drei";
import { canvasEvents } from "./viewer/canvasEvents";
import { Canvas } from "@react-three/fiber";
import { useRenderedFrame, type FrameObserver } from "../hooks/useRenderedFrame";
import { useEffect, useMemo, useState } from "react";
import type { BufferGeometry } from "three";
import { useCADModel } from "../hooks/useCADModel";
import type { Annotation3D } from "../types";
import ModelAnnotations from "./ModelAnnotations";
import { Icon } from "./ui/Icon";

interface Viewer3DProps {
  inline?:boolean; onFrame?:FrameObserver; onPreviewError?:(failed:boolean)=>void;
  stlUrl: string | null;
  fitRequest?: number;
  annotations?: Annotation3D[];
  showAnnotations?: boolean;
  selectedAnnotation?: string | null;
  onSelectAnnotation?: (id: string | null) => void;
  onToggleAnnotations?: () => void;
}

function useWebGLAvailability() {
  const [available] = useState(() => {
    const canvas = document.createElement("canvas");
    try {
      const context = canvas.getContext("webgl2")
        || canvas.getContext("webgl");
      const isAvailable = Boolean(context);
      context
        ?.getExtension("WEBGL_lose_context")
        ?.loseContext();
      return isAvailable;
    } catch {
      return false;
    }
  });

  return available;
}

function Scene({
  inline, onDraw, geometry,
  annotations,
  centerOffset,
  showAnnotations,
  selectedAnnotation,
  onSelectAnnotation,
}: {
  inline?:boolean; onDraw: ReturnType<typeof useRenderedFrame>;
  geometry: BufferGeometry;
  annotations: Annotation3D[];
  centerOffset: [number, number, number];
  showAnnotations: boolean;
  selectedAnnotation: string | null;
  onSelectAnnotation: (id: string | null) => void;
}) {
  return (
    <>
      <mesh castShadow receiveShadow geometry={geometry} onAfterRender={onDraw}>
        <meshStandardMaterial color={"#d9dce1"} metalness={.09} roughness={.48} />
      </mesh>
      <ModelAnnotations annotations={annotations} centerOffset={centerOffset} onSelect={onSelectAnnotation} selectedId={selectedAnnotation} visible={showAnnotations} />
      <OrbitControls enableDamping={false} makeDefault />
      {!inline && <Grid rotation={[Math.PI / 2, 0, 0]} position={[0,0,geometry.boundingBox?.min.z ?? 0]} cellColor="#dde1e4" cellSize={10} fadeDistance={400} infiniteGrid sectionColor="#c1c8ce" sectionSize={50} />}
    </>
  );
}

function LoadedViewer({
  inline, onFrame, onPreviewError, stlUrl,
  annotations,
  showAnnotations,
  selectedAnnotation,
  onSelectAnnotation,
  onToggleAnnotations, fitRequest,
}: {
  inline?:boolean; onFrame?:FrameObserver; onPreviewError?:(failed:boolean)=>void;
  stlUrl: string;
  fitRequest?: number;
  annotations: Annotation3D[];
  showAnnotations: boolean;
  selectedAnnotation: string | null;
  onSelectAnnotation?: (id: string | null) => void;
  onToggleAnnotations?: () => void;
}) {
  const { geometry, isLoading, error, centerOffset, loadedUrl, retry } = useCADModel(stlUrl);
  const frame = useMemo(() => loadedUrl ? {kind:"stl" as const,url:loadedUrl} : null, [loadedUrl]);
  const onDraw = useRenderedFrame(frame,inline,onFrame);
  const webGLAvailable = useWebGLAvailability();
  useEffect(() => { onPreviewError?.(Boolean(error) || webGLAvailable === false); }, [error,webGLAvailable,onPreviewError]);

  return (
    <div className="relative h-full w-full overflow-hidden ww-studio">
      {isLoading ? (
        <div className="pointer-events-none absolute inset-0 z-10 flex items-center justify-center" role="status">
          <div className="flex items-center gap-2 rounded-md border border-[var(--line)] bg-white/90 px-4 py-2 type-body text-[var(--ink)] shadow-lg">
            <span className="h-4 w-4 animate-spin rounded-full border-2 border-[var(--agent)] border-t-transparent" />
            {String.fromCharCode(0x6b63, 0x5728, 0x52a0, 0x8f7d, 0x6a21, 0x578b)}
          </div>
        </div>
      ) : null}

      {error ? (
        <div className="ww-preview-error" role="alert">
          <div className="max-w-sm">
            <Icon className="mx-auto text-red-400" name="box" size={32} />
            <p className="mt-3 type-body  text-red-700">模型已生成，预览加载失败</p>
            {geometry && <p>当前保留切换前的画面</p>}
            <button type="button" className="workspace-button" onClick={retry}>重新加载模型</button>
          </div>
        </div>
      ) : null}
      {webGLAvailable === false ? (
        <div className="flex h-full items-center justify-center px-6 text-center" role="status">
          <div className="max-w-md">
            <Icon className="mx-auto text-amber-500" name="box" size={32} />
            <p className="mt-3 type-body  text-[var(--ink)]">当前浏览器无法创建 3D 画布</p>
            <p className="mt-1 type-body  text-[var(--muted)]">
              {geometry
                ? "STL 文件已成功读取，但 WebGL 不可用。请启用浏览器硬件加速后重新打开模型。"
                : "正在验证 STL 文件；请启用浏览器硬件加速后重新打开模型。"}
            </p>
          </div>
        </div>
      ) : (
        <>
          {annotations.length > 0 ? (
            <button
              aria-checked={showAnnotations}
              aria-label={String.fromCharCode(0x663e, 0x793a, 0x5de5, 0x7a0b, 0x6807, 0x6ce8)}
              className="absolute right-3 top-3 z-10 flex min-h-11 items-center gap-2 rounded-md border border-[var(--line)] bg-white/90 px-3 type-control  text-[var(--ink)] shadow-lg backdrop-blur-sm"
              onClick={onToggleAnnotations}
              role="switch"
              title={String.fromCharCode(0x663e, 0x793a, 0x5de5, 0x7a0b, 0x6807, 0x6ce8)}
              type="button"
            >
              <span className={`relative h-5 w-9 rounded-full transition-colors ${showAnnotations ? "bg-emerald-600" : "bg-[var(--line-strong)]"}`}>
                <span className={`absolute top-0.5 h-4 w-4 rounded-full bg-white transition-transform ${showAnnotations ? "translate-x-[18px]" : "translate-x-0.5"}`} />
              </span>
              {String.fromCharCode(0x5de5, 0x7a0b, 0x6807, 0x6ce8)} {annotations.length}
            </button>
          ) : null}
          <Canvas frameloop="demand" events={canvasEvents} className="absolute inset-0" flat shadows="percentage" camera={{ fov: productFov, up: [0,0,1], position: [150, 150, 150] }}>
            <StudioLight bounds={geometry?.boundingBox ?? null} ground={!!inline} />
            <CameraFit bounds={geometry?.boundingBox || null} request={fitRequest} />
            {geometry ? (
              <Scene inline={inline} onDraw={onDraw}
                annotations={annotations}
                centerOffset={centerOffset}
                geometry={geometry}
                onSelectAnnotation={onSelectAnnotation || (() => {})}
                selectedAnnotation={selectedAnnotation}
                showAnnotations={showAnnotations}
              />
            ) : null}
          </Canvas>
        </>
      )}
    </div>
  );
}

export default function Viewer3D({
  inline, onFrame, onPreviewError, stlUrl, fitRequest,
  annotations = [],
  showAnnotations = false,
  selectedAnnotation = null,
  onSelectAnnotation,
  onToggleAnnotations,
}: Viewer3DProps) {
  if (!stlUrl) {
    return (
      <div className="flex h-full w-full items-center justify-center overflow-hidden ww-studio px-6 text-center">
        <div>
          <Icon className="mx-auto text-[var(--faint)]" name="box" size={42} />
          <p className="mt-3 type-body  text-[var(--muted)]">{String.fromCharCode(0x33, 0x44, 0x20, 0x6a21, 0x578b, 0x5c06, 0x5728, 0x751f, 0x6210, 0x540e, 0x663e, 0x793a)}</p>
          <p className="mt-1 type-body text-[var(--faint)]">{String.fromCharCode(0x62d6, 0x52a8, 0x65cb, 0x8f6c, 0xff0c, 0x6eda, 0x8f6e, 0x7f29, 0x653e, 0xff0c, 0x53f3, 0x952e, 0x5e73, 0x79fb)}</p>
        </div>
      </div>
    );
  }

  return (
    <LoadedViewer onPreviewError={onPreviewError} inline={inline} onFrame={onFrame}
      annotations={annotations}
      fitRequest={fitRequest}
      onSelectAnnotation={onSelectAnnotation}
      onToggleAnnotations={onToggleAnnotations}
      selectedAnnotation={selectedAnnotation}
      showAnnotations={showAnnotations}
      stlUrl={stlUrl}
    />
  );
}
