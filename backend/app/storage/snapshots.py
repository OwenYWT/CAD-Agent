"""Pure snapshot conversions shared by SQLite and PostgreSQL."""


def snapshot_status(result: dict) -> str:
    if not result.get("success"):
        return "fail"
    verdict = (result.get("inspect_report") or {}).get("verdict")
    return verdict if verdict in {"pass", "warn", "fail"} else "unknown"


def restored_snapshot_result(snapshot: dict) -> dict:
    restored_result = dict(snapshot["result"] or {})
    restored_result["snapshot_id"] = snapshot["id"]
    restored_result["version"] = snapshot["version"]
    restored_result["panel_id"] = snapshot["panel_id"]
    if not restored_result.get("files"):
        restored_result["files"] = snapshot.get("files") or {}
    for field in (
        "params",
        "parameters",
        "validation",
        "inspect_report",
        "repair_history",
        "assembly_parts",
        "available_exports",
        "inspect_verdict",
    ):
        if not restored_result.get(field):
            value = snapshot.get(field)
            if value is not None:
                restored_result[field] = value
    if not restored_result.get("status") and snapshot.get("status") is not None:
        restored_result["status"] = snapshot["status"]
    return restored_result
