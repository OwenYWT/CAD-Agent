"""Compare declared quantities in two saved FreeCAD state artifacts."""

import math

from app.freecad.state_projector import BOUNDS_METHOD
from app.freecad.state_contract import observed_quantities, read_verified_state_artifact


def modification_checks(base, candidate, modification, *, base_fcstd_sha256=None):
    before, after = observed_quantities(base), observed_quantities(candidate)
    # Old snapshots can contain tessellation-dependent extents. Never compare
    # them to an optimal BRep measurement, even when the numbers coincide.
    comparable = candidate.get("bounds_method") == BOUNDS_METHOD
    if base.get("bounds_method") != BOUNDS_METHOD:
        captured = candidate.get("base_bounds") or {}
        comparable = (comparable and bool(base_fcstd_sha256)
                      and captured.get("fcstd_sha256") == base_fcstd_sha256
                      and captured.get("bounds_method") == BOUNDS_METHOD)
        if comparable:
            measured = observed_quantities(captured)
            for key, old in list(before.items()):
                if old.property_type == "shape.bounds_mm":
                    if key in measured and old.signature == measured[key].signature:
                        before[key] = measured[key]
                    else:
                        del before[key]
    checks = []
    for group in ("parameter_updates", "preserve", "expected_linkage"):
        for item in modification.get(group, []):
            key = item if group == "preserve" else item["parameter_id"]
            a, b = before.get(key), after.get(key)
            expected = (a.value if a else None) if group == "preserve" else item["value"]
            status = "unverified"
            if (a and b and a.signature == b.signature
                    and (a.property_type != "shape.bounds_mm" or comparable)):
                if "Integer" in a.property_type:
                    passed = b.value == expected
                else:
                    tolerance = 1e-7
                    if a.property_type == 'shape.bounds_mm':
                        # A preserved extent is a second independent measurement.
                        target_error = a.bounds_error_mm if group == 'preserve' else math.ulp(expected) / 2
                        tolerance = b.bounds_error_mm + target_error
                    passed = math.isclose(b.value, expected, rel_tol=0, abs_tol=tolerance)
                status = "passed" if passed else "failed"
            checks.append(
                dict(
                    kind=group,
                    quantity=key,
                    before=a.value if a else None,
                    after=b.value if b else None,
                    expected=expected,
                    unit=a.unit if a else None,
                    status=status,
                )
            )
    return checks


async def verify_saved_modification(base_rows, final_rows, modification):
    base, before_sha = await read_verified_state_artifact(
        base_rows,
        require_v2=True,
        expected_sha256=modification["expected_state_sha256"],
    )
    candidate, after_sha = await read_verified_state_artifact(
        final_rows, require_v2=True
    )
    originals = [row["sha256"] for row in base_rows if row["artifact_kind"] == "fcstd"]
    source_hash = originals[0] if len(originals) == 1 else None
    return modification_checks(base, candidate, modification, base_fcstd_sha256=source_hash), {
        "base": before_sha,
        "candidate": after_sha,
    }
