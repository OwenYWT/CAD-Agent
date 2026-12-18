import { useLayoutEffect, useRef } from "react";
import type { WebGLRenderer } from "three";

import type {RenderedFrame} from "../adapters/previewExport";
export type FrameObserver = (frame:RenderedFrame | null) => void;

// Invoked by the mesh after its draw call. A fetched file alone proves nothing
// about which revision is visible in the canvas.
export function useRenderedFrame(frame: RenderedFrame | null, inline?:boolean, notify?:FrameObserver) {
  // React and the Three renderer commit separately. An old mesh can still
  // finish drawing after it has been hidden or replaced in the workspace.
  const requested = useRef(frame);
  const drawn = useRef<RenderedFrame | null>(null);
  const lastFade = useRef("");
  const detach = useRef<(() => void) | null>(null);
  useLayoutEffect(() => {
    requested.current = frame;
    return () => {
      requested.current = null;
      detach.current?.();
      detach.current = null;
      if (drawn.current) {
        drawn.current = null;
        notify?.(null);
      }
    };
  },[frame,notify]);
  return (renderer:WebGLRenderer) => {
    if (!notify || !frame || requested.current !== frame || drawn.current === frame || renderer.getContext().isContextLost()) return;
    const element = renderer.domElement;
    if (!element.isConnected || !element.clientWidth || !element.clientHeight) return;
    const lost = () => {
      drawn.current = null;
      notify(null);
    };
    element.addEventListener("webglcontextlost",lost,{once:true});
    detach.current = () => element.removeEventListener("webglcontextlost",lost);
    drawn.current = frame;
    const id = frame.kind === "native" ? frame.documentId + ":" + frame.revisionId : frame.url;
    if (inline && lastFade.current !== id && !matchMedia("(prefers-reduced-motion: reduce)").matches) {
      element.animate?.([{opacity:0},{opacity:1}],{duration:250,easing:"ease-out"});
    }
    lastFade.current = id;
    notify(frame);
  };
}
