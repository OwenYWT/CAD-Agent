import assert from "node:assert/strict";
import test from "node:test";

import { DEFAULT_MANUFACTURING_PROFILE, MANUFACTURING_PROFILE_PRESETS, formatManufacturingProfile, projectManufacturingProfile } from "../src/utils/manufacturingProfiles.ts";

test("provides FDM PLA as the default manufacturing profile", () => {
  assert.equal(DEFAULT_MANUFACTURING_PROFILE.process, "fdm");
  assert.equal(DEFAULT_MANUFACTURING_PROFILE.material, "PLA");
  assert.equal(DEFAULT_MANUFACTURING_PROFILE.nozzle_diameter_mm, 0.4);
  assert.equal(DEFAULT_MANUFACTURING_PROFILE.layer_height_mm, 0.2);
  assert.deepEqual(DEFAULT_MANUFACTURING_PROFILE.build_volume_mm, [220, 220, 250]);
});

test("formats manufacturing profile for user-visible context", () => {
  assert.equal(
    formatManufacturingProfile(DEFAULT_MANUFACTURING_PROFILE),
    "FDM PLA - \u55b7\u5634 0.4mm - \u5c42\u9ad8 0.2mm - 220x220x250mm",
  );
  assert.equal(MANUFACTURING_PROFILE_PRESETS.some((preset) => preset.id === "fdm-petg"), true);
});

test("only a selected manufacturing preset supplies process settings", () => {
  assert.equal(projectManufacturingProfile(null), null);
  assert.equal(projectManufacturingProfile("CNC 加工，材料不要 6061，使用 7075"), null);
  assert.equal(projectManufacturingProfile("使用 PETG，喷嘴 0.6 mm，层高 0.3 mm。"), null);
  assert.equal(projectManufacturingProfile("fdm-petg")?.material, "PETG");
  assert.equal(projectManufacturingProfile("fdm-petg")?.layer_height_mm, 0.2);
});

test("keeps CNC, stock material and cutter distinct from the print preset", () => {
  const cnc = projectManufacturingProfile("cnc");
  assert.equal(cnc?.process, "cnc");
  assert.equal(cnc?.min_end_mill_diameter_mm, undefined);
  assert.deepEqual(cnc?.build_volume_mm, []);
  assert.equal(projectManufacturingProfile("fdm-petg")?.min_end_mill_diameter_mm, undefined);
});
