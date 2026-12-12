import type { ManufacturingProfile } from "../types";

export interface ManufacturingProfilePreset {
  id: string;
  label: string;
  description: string;
  profile: ManufacturingProfile;
}

export const DEFAULT_MANUFACTURING_PROFILE: ManufacturingProfile = {
  process: "fdm",
  material: "PLA",
  nozzle_diameter_mm: 0.4,
  layer_height_mm: 0.2,
  build_volume_mm: [220, 220, 250],
};

export const MANUFACTURING_PROFILE_PRESETS: ManufacturingProfilePreset[] = [
  {
    id: "fdm-pla",
    label: "FDM PLA",
    description: "\u901a\u7528\u684c\u9762 FDM 3D \u6253\u5370",
    profile: DEFAULT_MANUFACTURING_PROFILE,
  },
  {
    id: "fdm-petg",
    label: "FDM PETG",
    description: "\u66f4\u9002\u5408\u529f\u80fd\u4ef6\u548c\u8010\u7528\u4ef6",
    profile: {
      process: "fdm",
      material: "PETG",
      nozzle_diameter_mm: 0.4,
      layer_height_mm: 0.2,
      build_volume_mm: [220, 220, 250],
    },
  },
  {
    id: "sla-resin",
    label: "SLA Resin",
    description: "\u9002\u5408\u9ad8\u7ec6\u8282\u6811\u8102\u6253\u5370",
    profile: {
      process: "sla",
      material: "Resin",
      nozzle_diameter_mm: null,
      layer_height_mm: 0.05,
      build_volume_mm: [120, 68, 150],
    },
  },
  {
    id: "cnc",
    label: "CNC",
    description: "数控铣削加工",
    profile: { process: "cnc", material: "待确认", nozzle_diameter_mm: null, layer_height_mm: null, build_volume_mm: [] },
  },
  {
    id: "generic",
    label: "Generic",
    description: "不预设特定制造工艺",
    profile: {
      process: "generic",
      material: "Generic",
      nozzle_diameter_mm: null,
      layer_height_mm: null,
      build_volume_mm: [220, 220, 250],
    },
  },
];

export function getManufacturingProfilePreset(id: string) {
  return MANUFACTURING_PROFILE_PRESETS.find((preset) => preset.id === id) || MANUFACTURING_PROFILE_PRESETS[0];
}

// The explicit selector takes precedence. Process settings never supply part dimensions.
export function projectManufacturingProfile(prompt: string, selectedId: string | null) {
  const clauses = prompt.split(/[，,。；;\n]/);
  const positive = clauses.map(clause => clause.split(/不(?:用|要|使用|采用|适合)|无需|禁止|避免|\b(?:without|avoid|not|no)\b/i, 1)[0]).join(",");
  const cnc = /\bCNC\b|数控铣削/i.test(positive);
  const cutterClause = /^\s*最小(?:直径的)?(?:平底)?立铣刀(?:直径)?\s*(?:是|为|[:：=])?\s*[ØøΦφ]?\s*(\d+(?:\.\d+)?)\s*(?:mm|毫米)\s*[.!！?？]?\s*$/i;
  const tool = clauses.map(clause => clause.match(cutterClause)).find(Boolean);
  const polymer = positive.match(/\b(?:PETG|PLA)\b/i)?.[0].toUpperCase();
  const inferred = cnc || tool ? "cnc" : polymer ? `fdm-${polymer.toLowerCase()}` : null;
  const id = selectedId ?? inferred ?? "fdm-pla";
  const preset = {
    ...getManufacturingProfilePreset(id),
    conflictingLabel: inferred && inferred !== id ? getManufacturingProfilePreset(inferred).label : null,
  };
  if (preset.profile.process === "fdm") {
    const profile = { ...preset.profile };
    for (const clause of clauses) {
      const setting = clause.match(/^\s*(喷嘴(?:直径)?|层高)\s*(?:是|为|[:：=])?\s*(\d+(?:\.\d+)?)\s*(?:mm|毫米)\s*[.!！?？]?\s*$/i);
      if (setting) profile[setting[1] === "层高" ? "layer_height_mm" : "nozzle_diameter_mm"] = Number(setting[2]);
    }
    return { ...preset, profile };
  }
  if (id !== "cnc") return preset;
  const alloy = positive.match(/(?<![\w.-])(?:6061|7075)(?:[ -]?T(?:6511|651|6|4))?(?![\w-])/i)?.[0];
  return { ...preset, profile: { ...preset.profile, material: alloy?.toUpperCase().replace(/[ -]?(?=T)/, "-") || preset.profile.material,
    ...(tool && Number(tool[1]) > 0 && Number(tool[1]) <= 1000 ? { min_end_mill_diameter_mm: Number(tool[1]) } : {}) } };
}

export function formatManufacturingProfile(profile: ManufacturingProfile) {
  const process = profile.process === "laser_cut" ? "\u6fc0\u5149\u5207\u5272" : profile.process.toUpperCase();
  const parts = [`${process} ${profile.material}`.trim()];
  if (profile.nozzle_diameter_mm != null) parts.push(`\u55b7\u5634 ${profile.nozzle_diameter_mm}mm`);
  if (profile.min_end_mill_diameter_mm != null) parts.push(`最小立铣刀 Ø${profile.min_end_mill_diameter_mm}mm`);
  if (profile.layer_height_mm != null) parts.push(`\u5c42\u9ad8 ${profile.layer_height_mm}mm`);
  if (profile.build_volume_mm?.length) parts.push(`${profile.build_volume_mm.join("x")}mm`);
  return parts.join(" - ");
}
