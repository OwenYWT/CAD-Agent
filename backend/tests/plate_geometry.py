"""Independent dimensional checks for the real plate fixture."""
import math

import pytest


def assert_centered_cut(feature: dict, radius: float, *, outer_chamfer: float = 0) -> None:
    shape = feature['shape']
    low, high = shape['bounds_mm']['min'], shape['bounds_mm']['max']
    assert [b-a for a,b in zip(low, high)] == pytest.approx([100,60,10])
    # Twelve triangular prisms between corner cubes. Each of the eight
    # corners retains one tetrahedron with one sixth of its cube's volume.
    c = outer_chamfer
    edges = 4 * sum(length - 2*c for length in (100, 60, 10)) * c**2 / 2
    corners = 8 * 5 * c**3 / 6
    assert shape['volume'] == pytest.approx(100*60*10 - math.pi*radius**2*10 - edges - corners)
    circular = [b for b in feature['topology_bindings'] if b['geometry'] == 'circular']
    assert len(circular) == 2
    for binding in circular:
        assert binding['radius_mm'] == pytest.approx(radius)
        assert [binding['center']['x']-low[0], binding['center']['y']-low[1]] == pytest.approx([50,30])
    assert sorted(b['center']['z'] for b in circular) == pytest.approx([low[2], high[2]])
