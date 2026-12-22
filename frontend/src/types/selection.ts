export type TopologyBinding = { schema_version: "topology-selector.v1"; backend: "freecad";
    revision_id: string; object_name: string; subelement_kind: "face" | "edge";
    geometry: "planar" | "circular"; axis: "x" | "y" | "z"; extreme: "min" | "max";
    radius_mm?: number; center?: { x: number; y: number; z: number }; tolerance_mm: number };

export type NativeTopologyBinding = {schema_version:"topology-selector.v2"; backend:"freecad";
  revision_id:string; object_name:string; subelement_kind:"face"|"edge"; reference_id:string};

export interface SelectionContext {
  revision_id: string; state_version: number; feature_ids: string[];
  upstream_parameter_id?: string;
  topology_selector?: TopologyBinding | NativeTopologyBinding | null;
}
