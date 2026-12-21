"""Small, descriptive diffs of two projected native states. Never acceptance evidence."""
from __future__ import annotations

from app.freecad.reference_geometry import normalize_reference_state
from app.freecad.semantic_state import semantic_delta

# Ignore incidental fields (timestamps, transient selection, index and inspector metadata).
_FIELDS = ("type_id", "label", "is_valid", "out", "global_placement", "geometry_sha256",
           "sketch_constraints_sha256", "expressions", "shape", "structure", "release_component")


def _solver(obj):
    sketch = obj.get("sketch") or {}
    constraints = ((obj.get("inspection") or {}).get("constraints") or {}).get("items", ())
    solver = {key: sketch[key] for key in ("fully_constrained", "solver_status", "constraint_status",
                                          "degrees_of_freedom") if key in sketch}
    if constraints and all(isinstance(c.get("driving"), bool) for c in constraints):
        solver["driving"] = [c["driving"] for c in constraints]
    return solver or None


def _snapshot(state: dict) -> dict:
    state = normalize_reference_state(state)
    parameters = {}
    for item in state.get("parameters") or ():
        if not item.get("object_name") or not item.get("id"):
            continue  # Older snapshots do not necessarily have projected drivers.
        parameters.setdefault(item["object_name"], {})[item["id"]] = (
            item.get("value"), item.get("unit"), item.get("property_type"), item.get("editable")
        )
    return {"features": [
        {"id": obj["name"], **{k: obj.get(k) for k in _FIELDS},
         "solver": _solver(obj), "fingerprint_kind": obj.get("geometry_fingerprint_kind"),
         "constraints": ((obj.get("inspection") or {}).get("constraints") or {}).get("items", []),
         "parameters": parameters.get(obj["name"], {})}
        for obj in state.get("objects", ()) if obj["name"] != "CADAgentLedger"
    ]}


def _geometry(item: dict) -> dict | None:
    shape = item.get("shape")
    if not shape or item.get("is_valid") is not True:
        return None
    return {"bounds_mm": shape.get("bounds_mm"), "solids": shape.get("solids"),
            "volume_mm3": shape.get("volume") if shape.get("solids") else None}


def state_changes(before: dict, after: dict) -> dict:
    """Compare adjacent saved states by internal name, independent of selection order.

    Absence of a comparable fingerprint never constitutes a preservation check.
    """
    baseline = _snapshot(before)
    previous = {f["id"]: f for f in baseline["features"]}
    diff = semantic_delta(baseline, _snapshot(after))
    rows = []
    incomplete = 0
    for new in diff["upserted"]:
        name = new["id"]
        old = previous.get(name, {})
        fields = []
        missing = False
        for key in (*_FIELDS, "solver"):
            left, right = old.get(key), new.get(key)
            if left == right:
                continue
            if old and (left is None or right is None or
                        key == "geometry_sha256" and old["fingerprint_kind"] != new["fingerprint_kind"]):
                missing = True
                continue
            if old and key == "solver":
                missing |= left.keys() != right.keys()
                if all(left[k] == right[k] for k in left.keys() & right.keys()):
                    continue
            fields.append(key)
        params = old.get("parameters", {})
        keys = sorted(k for k in params.keys() | new["parameters"].keys()
                      if params.get(k) != new["parameters"].get(k))
        if old and keys and (before.get("parameters") is None or after.get("parameters") is None):
            missing = True
            keys = []
        dimensions = []
        if old.get('type_id') == new.get('type_id') == 'Sketcher::SketchObject':
            left, right = old['constraints'], new['constraints']
            # A reindexed or retargeted constraint cannot serve as an inverse edit.
            if len(left) == len(right) and all(a | {'value': None} == b | {'value': None}
                                               for a, b in zip(left, right)):
                dimensions = [{'index': b['index'], 'type': b['type'], 'before': a['value'], 'after': b['value']}
                              for a, b in zip(left, right) if b.get('driving') is True
                              and a.get('value') is not None and b.get('value') is not None
                              and a['value'] != b['value']]
        incomplete += int(missing)
        if old and not fields and not keys and not dimensions:
            continue
        rows.append({
            "object": name, "change": "modified" if old else "added",
            "fields": fields,
            "before": _geometry(old), "after": _geometry(new), "valid": new.get("is_valid"),
            "parameters": [
                {"id": k, "before": params[k][0] if k in params else None,
                 "after": new["parameters"][k][0] if k in new["parameters"] else None,
                 "unit_before": params[k][1] if k in params else None,
                 "unit_after": new["parameters"][k][1] if k in new["parameters"] else None}
                for k in keys[:6]
            ],
            "omitted_parameters": max(0, len(keys) - 6),
            **({"constraint_changes": dimensions} if dimensions else {}),
        })
    for name in diff["removed"]:
        rows.append({"object": name, "change": "removed", "before": _geometry(previous[name]),
                     "after": None, "parameters": []})
    rows.sort(key=lambda row: (row.get("valid") is not False, row["change"] != "removed",
                               not (row["parameters"] or row.get("constraint_changes")), row["object"]))
    return {"schema_version": "freecad-changes.v1", "objects": rows[:16],
            "incomplete_objects": incomplete,
            "omitted_objects": max(0, len(rows) - 16),
            "total_objects": len(rows), "scope": "projected_state"}


def _review_values(check: dict, evidence: dict) -> list:
    """Population evidence covers the entire inventory. Project before truncating."""
    values = evidence.get("measured") or []
    group = check.get("hole_group")
    if not group:
        return values
    evaluation = (evidence.get("details") or {}).get("population_evaluation") or {}
    count, assignment = evaluation.get("feature_count"), evaluation.get("assignment")
    if (evidence.get("outcome") != "passed" or evaluation.get("outcome") != "passed"
            or type(count) is not int or count < 0 or not isinstance(assignment, dict)
            or group["group_id"] not in assignment or not all(isinstance(row, list) for row in assignment.values())):
        return []
    indices = [i for row in assignment.values() for i in row]
    if (len(indices) != count or any(type(i) is not int or not 0 <= i < count for i in indices)
            or len(set(indices)) != count):
        return []
    selected = assignment[group["group_id"]]
    if check["kind"] == "hole_count":
        return [len(selected)] if values == [count] else []
    return [values[i] for i in selected] if len(values) == count else []


def review_snapshot(manifest: dict, geometry: dict) -> dict:
    """Only called for the sealed FreeCAD output. Never infer a check from the diff."""
    changes = manifest.get("review_changes", manifest.get("native_changes"))
    contract = geometry.get("acceptance_contract") or {}
    by_id = {}
    for row in (geometry.get("acceptance") or {}).get("evidence", ()):
        key = row["check_id"]
        by_id[key] = row if key not in by_id else None
    checks = []
    for check in contract.get("checks", ()):
        row = by_id.get(check["check_id"]) or {}
        values = _review_values(check, row)
        checks.append({
            "id": check["check_id"], "condition": check["description"][:320],
            "kind": check.get("kind"),
            **({"hole_group_id": check["hole_group"]["group_id"]} if check.get("hole_group") else {}),
            "comparison": {k: v for k, v in (check.get("comparison") or {}).items()
                           if k in {"unit", "op", "value", "lower", "upper", "tolerance_minus", "tolerance_plus"}},
            **({"pattern": check["pattern"]} if check.get("pattern") else {}),
            **({"scope": {"centers_mm": check["scope"]["centers_mm"]}}
               if check.get("kind") == "hole_position" and (check.get("scope") or {}).get("centers_mm") else {}),
            "outcome": row.get("outcome", "indeterminate"),
            "measured": values[:8], "omitted": max(0, len(values) - 8),
        })
    checks.sort(key=lambda row: row["outcome"] == "passed")
    notices = [n for n in contract.get("verification_notices", ()) if n.get("status") == "unverified"]
    cited = {r.get("source_quote") for n in notices for r in n.get("source_refs", ())}
    limits = list(dict.fromkeys([n["message"] for n in notices] +
        [limit for limit in contract.get("verification_limits", ()) if limit not in cited]))
    return {"schema_version": "freecad-review.v1", "comparable": changes is not None,
            "incomplete_objects": changes.get("incomplete_objects", 0) if changes else 0,
            "objects": changes["objects"] if changes else [],
            "omitted_objects": changes["omitted_objects"] if changes else 0, "checks": checks[:48],
            "omitted_checks": max(0, len(checks) - 48),
            "unverified": [reason[:320] for reason in limits[:16]],
            "omitted_unverified": max(0, len(limits) - 16)}
