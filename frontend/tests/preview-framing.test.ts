import assert from 'node:assert/strict';
import test from 'node:test';
import { Box3, OrthographicCamera, PerspectiveCamera, Vector3 } from 'three';
import { fitProjection, productDirection, productFov } from '../src/components/viewer/framing.ts';

test('the product camera keeps all projected corners in view on narrow, wide and tall scenes', () => {
  for (const size of [[82,54,24],[2,2,1200],[360,9,3],[1,600,42]]) {
    const center = new Vector3(12,-47,23);
    const bounds = new Box3().setFromCenterAndSize(center,new Vector3(...size));
    for (const aspect of [752/340,288/282,.56,3]) {
      const direction = new Vector3(...productDirection).normalize();
      const up = new Vector3(0,0,1);
      const {distance,halfHeight} = fitProjection(bounds,direction,up,aspect,productFov);
      const width = halfHeight * aspect;
      for (const camera of [new PerspectiveCamera(productFov,aspect,.001,1e6),
          new OrthographicCamera(-width,width,halfHeight,-halfHeight,.001,1e6)]) {
        camera.position.copy(center).addScaledVector(direction,distance);
        camera.up.copy(up);
        camera.lookAt(center);
        camera.updateMatrixWorld();
        let fill = 0;
        for (const x of [bounds.min.x,bounds.max.x]) for (const y of [bounds.min.y,bounds.max.y])
          for (const z of [bounds.min.z,bounds.max.z]) {
            const point = new Vector3(x,y,z).project(camera);
            assert.ok(Math.abs(point.x) < .86 && Math.abs(point.y) < .94 && Math.abs(point.z) <= 1);
            fill = Math.max(fill,Math.abs(point.x),Math.abs(point.y));
          }
        assert.ok(fill >= .84);
      }
    }
  }
});
