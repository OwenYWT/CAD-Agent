"""Versioned user selection and validation against measured native state."""
from __future__ import annotations

from uuid import UUID

from app.domain.selection import (SelectionContextV1, SelectionError, selected_targets,
                                  validate_selected_operations as validate_selected_operations)
from app.contracts.body_scope import BODY_WRITES
from app.topology.contracts import FREECAD_SELECTOR


def freeze_selection(projection: dict, selection: SelectionContextV1, *,
                     revision_id: UUID, state_version: int, objective: str, native_catalog: dict | None = None) -> dict:
    if selection.revision_id != revision_id or selection.state_version != state_version:
        raise SelectionError("选择来自旧版本，请在当前已提交版本中重新选择目标")
    if str(projection.get("revision_id")) != str(revision_id) or not projection.get("fcstd"):
        raise SelectionError("选择目标需要可核验的原生文档检查点")
    by_id = {feature["id"]: feature for feature in projection.get("features", [])}
    if any(str(key) not in by_id for key in selection.feature_ids):
        raise SelectionError("选择的特征不存在于此文档版本，请重新选择")
    features = [by_id[str(key)] for key in selection.feature_ids]
    if any(f.get("type") in {"App::Plane", "App::Line", "App::Point", "App::Origin"} for f in features):
        raise SelectionError("基准显示对象不支持此原生修改，请选择实际建模特征")
    if selection.upstream_parameter_id:
        dependencies = {key for f in features for key in f.get("dependencies", [])}
        if not projection.get("parameter_state_sha256") or not any(
                p["id"] == selection.upstream_parameter_id and p["editable"]
                for key in dependencies for p in by_id[key].get("parameters", [])):
            raise SelectionError("需要在当前版本明确选择一个可编辑的直接上游参数")
    selector = selection.topology_selector
    if selector:
        if selector.subelement_kind != 'edge':
            raise SelectionError("面仅支持测量。请明确选择可用于圆角或倒角的边。")
        feature = features[0]
        if selector.schema_version == 'topology-selector.v2':
            from app.contracts.native_references import selectors, validate_catalog
            if native_catalog is None:
                raise SelectionError('此版本没有经过核验的完整原生引用目录，请重新选择')
            validate_catalog(native_catalog, projection['fcstd']['sha256'])
            bindings = [FREECAD_SELECTOR.validate_python(b) for b in selectors(native_catalog, feature['kernel_name'], revision_id)]
        else:
            bindings = [FREECAD_SELECTOR.validate_python(b) for b in feature.get('topology_bindings', [])]
        if selector.object_name != feature["kernel_name"] or selector not in bindings:
            raise SelectionError("子元素没有完整且唯一的测量依据，不能猜测 Face/Edge 或邻近位置")
    return {**selection.model_dump(mode="json"),
            "parameter_state_sha256": projection.get("parameter_state_sha256"),
            "features": [{"feature_id": f["id"], "kernel_name": f["kernel_name"],
                          "label": f["label"], "type": f.get("type")} for f in features]}


def selected_action_restriction(action: str, state: dict) -> str | None:
    """Preconditions independent of arguments. Specific targets are validated on the full plan."""
    selection = state.get("selection_context")
    if not selection:
        return None
    if action == "api.execute":
        return "This action cannot be limited to the selected feature."
    if selection.get("topology_selector") and action not in {
        "feature.fillet", "feature.chamfer", "document.inspect", "document.export"
    }:
        return "A frozen subelement only permits fillet or chamfer with the exact selector."
    if action in BODY_WRITES:
        objects = {obj["name"]: obj for obj in state.get("objects", [])}
        if not any(objects[k].get("type_id") == "PartDesign::Body" for k in selected_targets(selection, objects)):
            return "Creating a sketch or body feature requires selecting its PartDesign::Body."
    return None
