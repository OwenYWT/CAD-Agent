"""Compare declared quantities in two saved FreeCAD state artifacts."""

import math

from app.freecad.state_contract import observed_quantities, read_verified_state_artifact


def modification_checks(base, candidate, modification):
    before, after = observed_quantities(base), observed_quantities(candidate)
    checks = []
    for group in ("parameter_updates", "preserve", "expected_linkage"):
        for item in modification.get(group, []):
            key = item if group == "preserve" else item["parameter_id"]
            a, b = before.get(key), after.get(key)
            expected = (a[0] if a else None) if group == "preserve" else item["value"]
            status = "unverified"
            if a and b and a[1:] == b[1:]:
                # FreeCAD stores lengths in mm and angles in degrees. Integers are exact.
                tolerance = 0 if "Integer" in a[3] else 1e-7
                if a[3] == 'shape.bounds_mm':
                    # Each extremum carries OCCT linear precision. A length
                    # subtracts two extrema; preservation compares two states.
                    tolerance *= (2 if key.endswith('Length') else 1) * (2 if group == 'preserve' else 1)
                status = (
                    "passed"
                    if math.isclose(b[0], expected, rel_tol=0, abs_tol=tolerance)
                    else "failed"
                )
            checks.append(
                dict(
                    kind=group,
                    quantity=key,
                    before=a[0] if a else None,
                    after=b[0] if b else None,
                    expected=expected,
                    unit=a[1] if a else None,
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
    return modification_checks(base, candidate, modification), {
        "base": before_sha,
        "candidate": after_sha,
    }
