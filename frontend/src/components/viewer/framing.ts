import { Box3, Vector3 } from "three";

// Fit the eight projected corners, including the near side of a deep assembly.
// Use a narrower field of view for a less foreshortened product view.
export const productDirection: [number, number, number] = [.62, -1, .64];
export const productFov = 17;

export function fitProjection(bounds: Box3, direction: Vector3, up: Vector3, aspect: number, fov: number) {
  const half = bounds.getSize(new Vector3()).multiplyScalar(.5);
  const right = up.clone().cross(direction).normalize();
  if (right.lengthSq() === 0) right.set(1, 0, 0);
  const vertical = direction.clone().cross(right).normalize();
  const tangent = Math.tan(fov * Math.PI / 360);
  let distance = .001;
  let halfHeight = .001;
  for (const x of [-half.x, half.x]) for (const y of [-half.y, half.y]) for (const z of [-half.z, half.z]) {
    const point = new Vector3(x, y, z);
    const extent = Math.max(Math.abs(point.dot(right)) / (aspect * .85), Math.abs(point.dot(vertical)) / .93);
    halfHeight = Math.max(halfHeight, extent);
    distance = Math.max(distance, point.dot(direction) + extent / tangent);
  }
  return {distance, halfHeight};
}
