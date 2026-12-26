"""Wire identity and authorization of explicitly selected native modifications."""
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from app.contracts.body_scope import BODY_WRITES, body_inputs
from app.topology.contracts import FREECAD_SELECTOR, FreeCADSelector


class SelectionContextV1(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    revision_id: UUID
    state_version: int = Field(ge=0, strict=True)
    feature_ids: tuple[UUID, ...] = Field(min_length=1, max_length=8)
    topology_selector: FreeCADSelector | None = None
    upstream_parameter_id: str | None = Field(default=None, min_length=3, max_length=161)

    @model_serializer(mode="wrap")
    def wire(self, handler):
        result = handler(self)
        if self.upstream_parameter_id is None:
            result.pop("upstream_parameter_id", None)
        return result

    @model_validator(mode="after")
    def unique_targets(self):
        if len(set(self.feature_ids)) != len(self.feature_ids):
            raise ValueError("选择目标不能重复")
        if self.topology_selector and self.upstream_parameter_id:
            raise ValueError("面边选择不能同时改写上游参数")
        if self.topology_selector and (
            self.topology_selector.revision_id != self.revision_id or len(self.feature_ids) != 1
        ):
            raise ValueError("子元素选择必须属于同一版本中的一个特征")
        return self


class SelectionError(ValueError):
    code = "selection_invalid"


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


def validate_selected_operations(plan, base_state: dict) -> dict[str, str] | None:
    """Authorize a plan and bind selected writes by their final operation IDs."""
    selection = base_state.get("selection_context")
    if not selection:
        return None
    objects = {obj["name"]: obj for obj in base_state.get("objects", [])}
    allowed = selected_targets(selection, objects)
    bodies = {name for name in allowed if objects[name].get("type_id") == "PartDesign::Body"}
    writes = {}
    tips: dict[str, str | None] = {}
    owners: dict[str, set[str]] = {}
    for name, obj in objects.items():
        structure = obj.get("structure") or {}
        if obj.get("type_id") == "PartDesign::Body" and structure.get("status") == "measured":
            tips[name] = structure.get("body_tip")
            for member in structure.get("members", ()):
                if member in objects:
                    owners.setdefault(member, set()).add(name)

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
        if action in BODY_WRITES:
            if action == "sketch.create":
                body = args.get("body", "Body")
            else:
                containers = set()
                for target in body_inputs(action, args):
                    require_target(target)
                    parents = owners.get(target, set())
                    if len(parents) != 1:
                        raise SelectionError(f"无法唯一确认 {target} 的所属 Body，请重新选择")
                    containers.update(parents)
                if len(containers) != 1:
                    raise SelectionError("同一原生特征的所有输入必须属于同一 Body")
                body, = containers
            if body not in bodies:
                raise SelectionError(f"新增特征需要明确选择所属 Body {body}，不能修改未选择的实体")
            allow_created(args["name"])
            owners[args["name"]] = {body}
            writes[operation.op_id] = body
            if action != "sketch.create":
                tips[body] = args["name"]
        elif action in {"feature.fillet", "feature.chamfer"}:
            target = args["target"]
            require_target(target)
            parents = {target} if target in bodies else owners.get(target, set())
            if len(parents) != 1:
                raise SelectionError("无法唯一确认修饰特征的所属 Body，请重新选择")
            body, = parents
            tip = tips.get(body)
            if not tip or owners.get(tip) != {body} or target not in {body, tip}:
                raise SelectionError("圆角或倒角只能作用于已确认的末端特征，请重新选择末端特征或其边")
            allow_created(args["name"])
            owners[args["name"]] = {body}
            tips[body] = args["name"]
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
    return writes
