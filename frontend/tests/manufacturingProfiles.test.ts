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

test("uses positive material clauses and applies specified FDM dimensions without changing the preset", () => {
  assert.equal(projectManufacturingProfile("数控铣削，使用 6061-T6", null).id, "cnc");
  assert.equal(projectManufacturingProfile("CNC 加工，材料不要 6061，使用 7075", null).profile.material, "7075");
  assert.equal(projectManufacturingProfile("CNC 加工不要 6061，使用 7075", null).profile.material, "7075");
  assert.equal(projectManufacturingProfile("Arduino enclosure PETG", null).id, "fdm-petg");
  for (const id of [null, "fdm-petg"]) {
    const { profile } = projectManufacturingProfile("使用 PETG，喷嘴 0.6 mm，层高 0.3 mm。", id);
    assert.deepEqual([profile.material, profile.nozzle_diameter_mm, profile.layer_height_mm], ["PETG", 0.6, 0.3]);
  }
  assert.equal(projectManufacturingProfile("", "fdm-petg").profile.layer_height_mm, 0.2);
});

test("keeps CNC, stock material and cutter distinct from the print preset", () => {
  const input = "NEMA 17 支架，采用 6061 铝合金，适合 CNC 加工，最小立铣刀是 Ø6 mm";
  const result = projectManufacturingProfile(input, null);
  assert.equal(result.id, "cnc");
  assert.equal(result.profile.material, "6061");
  assert.equal(result.profile.min_end_mill_diameter_mm, 6);
  assert.deepEqual(result.profile.build_volume_mm, []);
  const explicit = projectManufacturingProfile(input, "fdm-petg");
  assert.equal(explicit.profile.material, "PETG");
  assert.equal(explicit.conflictingLabel, "CNC");
  assert.equal(projectManufacturingProfile("外壳", "fdm-petg").conflictingLabel, null);
  assert.notEqual(projectManufacturingProfile("不要用 CNC 加工，采用 FDM", null).id, "cnc");
  assert.equal(projectManufacturingProfile("CNC 加工，钻孔 Ø6 mm", null).profile.min_end_mill_diameter_mm, undefined);
});
