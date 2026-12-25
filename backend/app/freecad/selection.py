"""Versioned user selection and validation against measured native state."""
from __future__ import annotations

from uuid import UUID

from app.domain.selection import SelectionContextV1
from app.topology.contracts import FREECAD_SELECTOR


class SelectionError(ValueError):
    code = "selection_invalid"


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


def selected_targets(selection: dict, objects: dict) -> set[str]:
    allowed = {f["kernel_name"] for f in selection["features"]}
    if not allowed or not allowed <= objects.keys():
        raise SelectionError("冻结的选择对象已缺失，不能推测替代目标")
    # Containment grants scope only when the user selected that real container.
    # OutList also includes attachment/support geometry: reading it must never
    # grant permission to change the support Pad of a selected Hole.
    pending = list(allowed)
    while pending:
        structure = objects[pending.pop()].get("structure") or {}
        if structure.get("status") != "measured":
            continue
        for member in structure.get("members", []):
            if member in objects and member not in allowed:
                allowed.add(member); pending.append(member)
    for name in tuple(allowed):
        if objects[name].get("type_id", "").startswith("PartDesign::"):
            allowed.update(dependency for dependency in objects[name].get("out", [])
                if objects.get(dependency, {}).get("type_id") == "Sketcher::SketchObject")
    return allowed


_PROFILE_FEATURES = {"feature.pad", "feature.pocket", "feature.hole"}
_BODY_FEATURES = {"feature.loft", "feature.sweep", "feature.revolve", "feature.polar_pattern", "feature.linear_pattern"}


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
    if action == "sketch.create" or action in _PROFILE_FEATURES or action in _BODY_FEATURES:
        objects = {obj["name"]: obj for obj in state.get("objects", [])}
        if not any(objects[k].get("type_id") == "PartDesign::Body" for k in selected_targets(selection, objects)):
            return "Creating a sketch or body feature requires selecting its PartDesign::Body."
    return None


def validate_selected_operations(plan, base_state: dict) -> None:
    """A provider may inspect the document but cannot silently edit another target."""
    selection = base_state.get("selection_context")
    if not selection:
        return
    objects = {obj["name"]: obj for obj in base_state.get("objects", [])}
    allowed = selected_targets(selection, objects)
    bodies = {name for name in allowed if objects[name].get("type_id") == "PartDesign::Body"}
    new_sketches = set()

    def require_target(name):
        if name not in allowed:
            raise SelectionError(f"操作试图修改选择范围之外的特征 {name}，请重新确认目标")

    def allow_created(name):
        if not name or name in objects or name in allowed:
            raise SelectionError("新增特征名称与现有范围冲突，不能覆盖已有对象")
        allowed.add(name)

    for operation in plan.operations:
        action, args = operation.action, operation.args
        if action=='document.export' and args.get('objects') is not None:
            raise SelectionError('选中特征修改不能同时改变文档导出范围')
        if action in {"document.inspect", "document.export"}:
            continue
        if selection.get("topology_selector") and action not in {"feature.fillet", "feature.chamfer"}:
            raise SelectionError("此操作不能限定到冻结的子元素；不得改写整个特征或其他孔")
        if action == "sketch.create":
            if args.get("body", "Body") not in bodies:
                raise SelectionError("新增草图需要明确选择所属 Body，不能在其他容器中创建几何")
            allow_created(args["name"]); new_sketches.add(args["name"])
        elif action in _PROFILE_FEATURES:
            require_target(args["profile"])
            if args["profile"] not in new_sketches and not bodies:
                raise SelectionError("新增实体特征需要明确选择所属 Body，不能借助依赖改变未选择的实体")
            allow_created(args["name"])
        elif action in _BODY_FEATURES:
            if not bodies:
                raise SelectionError("新增原生特征需要选择所属 Body，不能扩展对单个特征的修改授权")
            targets = args.get("profiles") or args.get("originals") or [args["profile"]]
            if action == "feature.sweep":
                targets = [*targets, args["path"]]
            for target in targets:
                require_target(target)
            allow_created(args["name"])
        elif action in {"feature.fillet", "feature.chamfer"}:
            require_target(args["target"]); allow_created(args["name"])
        elif action == "assembly.instance":
            require_target(args["source"]); allow_created(args["object"])
        elif action in {"property.set", "assembly.place"}:
            if action == "property.set" and selection.get("upstream_parameter_id") == (
                    f"{args['object']}.{args['property']}"):
                continue
            require_target(args["object"])
        elif action.startswith("sketch."):
            require_target(args["sketch"])
        else:
            raise SelectionError("此操作尚未定义选择范围，不能推测写入目标")
        if selection.get("topology_selector") and action in {"feature.fillet", "feature.chamfer"}:
            if FREECAD_SELECTOR.validate_python(args.get("selector") or {}) != FREECAD_SELECTOR.validate_python(selection["topology_selector"]):
                raise SelectionError("圆角或倒角必须使用本次冻结的子元素选择，不能替换为全部边")
