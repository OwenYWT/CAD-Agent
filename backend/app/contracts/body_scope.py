"""Body write operands shared by the plan validator and FreeCAD worker."""

PROFILE_FEATURES = frozenset({'feature.pad', 'feature.pocket', 'feature.hole', 'feature.revolve'})
PATTERNS = frozenset({'feature.polar_pattern', 'feature.linear_pattern'})
BODY_WRITES = PROFILE_FEATURES | PATTERNS | {'feature.loft', 'feature.sweep', 'sketch.create'}


def body_inputs(action, args):
    """All referenced members must belong to the same writable Body."""
    if action in PROFILE_FEATURES:
        return (args['profile'],)
    if action in PATTERNS:
        return tuple(args['originals'])
    if action == 'feature.loft':
        return tuple(args['profiles'])
    if action == 'feature.sweep':
        return (args['profile'], args['path'])
    raise ValueError(f'Not a body feature: {action}')
