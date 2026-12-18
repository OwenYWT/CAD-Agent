import { useThree } from "@react-three/fiber";
import { useEffect, useMemo } from "react";
import { Box3, Object3D, OrthographicCamera, Vector3 } from "three";

// The receiver is outside the selectable CAD meshes and never contributes to fit or measurement.
export default function StudioLight({bounds, ground}: {bounds: Box3 | null; ground: boolean}) {
  const element = useThree(state => state.gl.domElement);
  const invalidate = useThree(state => state.invalidate);
  useEffect(() => {
    const restore = () => invalidate();
    element.addEventListener("webglcontextrestored",restore);
    return () => element.removeEventListener("webglcontextrestored",restore);
  }, [element, invalidate]);
  const target = useMemo(() => {
    const object = new Object3D();
    bounds?.getCenter(object.position);
    return object;
  }, [bounds]);
  const {x, y, z} = target.position;
  const span = Math.max(bounds?.getSize(new Vector3()).length() || 1, .01);
  const radius = .64 * span;
  const camera = useMemo(() => new OrthographicCamera(-radius, radius, radius, -radius, span, 4 * span), [radius, span]);
  return <>
    <hemisphereLight args={["#ffffff", "#9399a3", 1.39]} />
    <primitive object={target} />
    <directionalLight target={target} castShadow intensity={2.4}
      position={[x - span * .7, y - span * .9, z + span * 2.4]}
      shadow-mapSize={[1024, 1024]} shadow-radius={12}
      shadow-normalBias={span * .00065} shadow-bias={-.00012}
      shadow-camera={camera} />
    <directionalLight target={target} intensity={.78} position={[x + span, y + 1.4 * span, z + span]} />
    {ground && bounds && <mesh position={[x, y, bounds.min.z - span * .001]} receiveShadow raycast={() => {}}>
      <planeGeometry args={[span * 3, span * 3]} />
      <shadowMaterial transparent opacity={.21} depthWrite={false} />
    </mesh>}
  </>;
}
