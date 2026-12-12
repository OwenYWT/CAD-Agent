/** User-supplied basis; references are never treated as independently verified measurements. */
export interface RequirementIntakePreview {
  dimensions: string;
  complete: boolean;
}

export interface RequirementBasis {
  schema_version: "requirement-basis.v1";
  target: string;
  purpose: string;
  design_scope?: "geometry" | "physical_fit";
  source_kind: "none" | "user_specification" | "user_measurement" | "reference";
  source_reference: string;
  dimensions: string;
  preserve?: string;
  expected_linkage?: string;
  fit_notes: string;
  concept_acknowledged: boolean;
}

export type PurchaseField = 'part_number'|'material'|'finish'|'stock';
export type DeliveryFormat = 'fcstd'|'step'|'stl'|'bom_json'|'bom_csv'|'pdf';
export interface WorkOrderSpec {
  work_order:string; filename_stem:string; required_formats:DeliveryFormat[]; required_fields:PurchaseField[];
}
