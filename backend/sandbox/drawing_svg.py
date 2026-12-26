"""Deterministic millimetre SVG output, shared with the isolated verification worker."""
from collections import defaultdict
from io import BytesIO
import math
from xml.etree import ElementTree

from ezdxf import path
from ezdxf.addons.drawing import Frontend, RenderContext, layout, svg
from ezdxf.math import arc_angle_span_deg


# The 0.01 mm drawing check applies across a diameter. Split its radial
# budget equally between analytic arc approximation and SVG serialization.
_POINT_ERROR_MM = .01 / 4


def _segments(arc):
    angle = math.tau if arc.dxftype() == 'CIRCLE' else math.radians(
        arc_angle_span_deg(arc.dxf.start_angle, arc.dxf.end_angle))
    if not math.isfinite(arc.dxf.radius) or arc.dxf.radius <= 0:
        raise ValueError('Invalid SVG arc radius')
    count = max(1, math.ceil(angle / (math.pi / 2)))
    # For the tangent cubic, the maximum squared normalized radius is
    # 1 + 4 sin(a/4)^6 / (27 cos(a/4)^2). sqrt(1+x)-1 <= x/2.
    while True:
        quarter = angle / (4 * count)
        if arc.dxf.radius * (2 / 27) * math.sin(quarter)**6 / math.cos(quarter)**2 <= _POINT_ERROR_MM:
            return count
        count *= 2


def _model_path(entity):
    kind = entity.dxftype()
    if kind in ('ARC', 'CIRCLE'):
        return path.make_path(entity, segments=_segments(entity))
    if kind in ('LWPOLYLINE', 'POLYLINE') and entity.has_arc:
        # The polyline API requests vertices, three per cubic.
        counts = [_segments(part) for part in entity.virtual_entities() if part.dxftype() == 'ARC']
        if counts:
            return path.make_path(entity, segments=3 * max(counts))
    return path.make_path(entity)


class _DrawingFrontend(Frontend):
    def _draw_model_path(self, entity, properties):
        # ezdxf renamed the drawing pipeline between the local and worker APIs.
        engine = self.pipeline if hasattr(self, 'pipeline') else self.designer
        engine.draw_path(_model_path(entity), properties)

    def draw_curve_entity(self, entity, properties):
        if entity.dxftype() in ('ARC', 'CIRCLE'):
            self._draw_model_path(entity, properties)
        else:
            super().draw_curve_entity(entity, properties)

    def draw_polyline_entity(self, entity, properties):
        if entity.has_arc and not entity.has_width:
            self._draw_model_path(entity, properties)
        else:
            super().draw_polyline_entity(entity, properties)


class _EndpointRenderer(svg.SVGRenderBackend):
    """Quantize absolute vertices once, before encoding relative SVG commands."""

    @staticmethod
    def make_path_str(path, close=False):
        snapped = path.clone()
        vertices = snapped.np_vertices()
        vertices.round(out=vertices)
        return svg.SVGRenderBackend.make_path_str(snapped, close)

    @staticmethod
    def make_polyline_str(points, close=False):
        from ezdxf.math import Vec2
        snapped = [Vec2(round(p.x), round(p.y)) for p in points]
        return svg.SVGRenderBackend.make_polyline_str(snapped, close)


class _DrawingBackend(svg.SVGBackend):
    make_backend = _EndpointRenderer


def visible_entities(document):
    context = RenderContext(document)
    return tuple(entity for entity in document.modelspace() if context.resolve_visible(entity))


def render_svg(document):
    backend = _DrawingBackend()
    _DrawingFrontend(RenderContext(document), backend).draw_layout(document.modelspace())
    # Auto-fit produces an empty SVG for horizontal/vertical
    # linework. Keep model-space scale and give the stroke a
    # viewport even on an axis with zero geometric span.
    settings = layout.Settings(fit_page=False)
    bounds = backend.player().bbox()
    if not bounds.has_data or max(bounds.size.x, bounds.size.y) <= 0:
        raise ValueError("SVG export has no visible drawing extent")
    minimum = max([settings.fixed_stroke_width] + [
        prop.lineweight for prop in backend.properties.values()
    ])
    # Layout represents page sizes to a tenth of a millimetre. Rounding
    # a rotated outline down would clip the actual export.
    page = layout.Page(*(math.ceil((span or minimum) * 10) / 10 for span in (bounds.size.x, bounds.size.y)))
    rendered = backend.get_xml_root_element(page, settings=settings)
    if not any(node.tag == "path" and node.get("d") for node in rendered.iter()):
        raise ValueError("SVG export contains no drawable paths")
    # The backend records the originating DXF handle for every rendered
    # primitive. An entity on an off/frozen layer has no visible recording.
    # Keep the player's actual paint order (including SORTENTSTABLE). For a
    # cut, one visible recording must correspond to exactly one source path.
    visible = tuple(prop.handle for _, prop, *_ in backend.player().recordings()
                    if prop.color[:7].lower() != backend.background[:7].lower()
                    and (len(prop.color) == 7 or int(prop.color[7:], 16) > 0))
    return ElementTree.tostring(rendered, encoding="utf-8", xml_declaration=True), visible


def check_svg_contours(data, geometry, expected_loops, *, source_handles):
    """Read the bound SVG in mm. Match every stroke and test its actual path graph.

    Only the deterministic worker export enters this reader. The expected
    control polygons come from DXF entities before style, dash and layout
    processing. A path's start and end alone cannot prove a curved contour.
    """
    from svgelements import SVG, CubicBezier, Line, Move, Path, Rect, Shape

    root = ElementTree.fromstring(data)
    x0, y0, width, height = map(float, root.get('viewBox', '').split())
    if (x0 or y0 or min(width, height) <= 0
            or root.get('preserveAspectRatio', 'xMidYMid meet') != 'xMidYMid meet'):
        raise ValueError('Unsupported SVG viewport for contour measurement')
    # Read paths in their original grid so topology and clipping do not
    # depend on a CSS pixel conversion. Apply the uniform meet transform
    # about the page centre when comparing with model-space millimetres.
    scales = []
    for key, extent in (('width', width), ('height', height)):
        value = root.get(key, '')
        if not value.endswith('mm') or not float(value[:-2]) > 0:
            return 'svg_missing_physical_scale'
        scales.append(float(value[:-2]) / extent)
        root.set(key, str(extent))
    scale = min(scales)
    image = SVG.parse(BytesIO(ElementTree.tostring(root)), on_error='raise')
    shapes = [element for element in image.elements() if isinstance(element, Shape)]
    if not shapes or not isinstance(shapes[0], Rect):
        return 'svg_missing_background'
    background = shapes[0].fill
    strokes = shapes[1:]
    if len(strokes) != len(geometry):
        return 'svg_cut_path_count_mismatch'
    by_handle = {entity.dxf.handle: entity for entity in geometry}
    if (len(by_handle) != len(geometry) or len(source_handles) != len(geometry)
            or set(source_handles) != by_handle.keys()):
        return 'svg_cut_source_mismatch'
    source = [_model_path(by_handle[handle]) for handle in source_handles]
    center = path.bbox(source, fast=True).center
    graph = defaultdict(list)
    for expected, actual in zip(source, strokes):
        if (not isinstance(actual, Path) or actual.stroke.value is None or actual.stroke == background
                or actual.stroke.alpha == 0 or actual.stroke_width <= 0 or actual.fill.value is not None
                or actual.values.get('stroke-dasharray') not in (None, 'none')):
            return 'svg_invalid_cut_stroke'
        vertices = []
        for segment in actual:
            if isinstance(segment, Move):
                if vertices:
                    return 'svg_discontinuous_cut_path'
                vertices.append(segment.end)
                continue
            if not isinstance(segment, (Line, CubicBezier)):
                return 'svg_unsupported_cut_path'
            a, b = tuple(segment.start), tuple(segment.end)
            if a == b:
                return 'svg_collapsed_cut_segment'
            graph[a].append(b)
            graph[b].append(a)
            vertices.extend(list(segment)[1:])
        controls = list(expected.control_vertices())
        if len(vertices) != len(controls) or len(actual) != len(expected) + 1:
            return 'svg_cut_segments_mismatch'
        for point, reference in zip(vertices, controls):
            x = (point.x - width / 2) * scale
            y = (height / 2 - point.y) * scale
            if not math.hypot(x - (reference.x - center.x), y - (reference.y - center.y)) <= _POINT_ERROR_MM:
                return 'svg_cut_geometry_mismatch'
        x0, y0, x1, y1 = actual.bbox()
        if not (0 <= x0 <= x1 <= width and 0 <= y0 <= y1 <= height):
            return 'svg_clipped_cut_path'

    # Exact equality on the serialized grid. A visible gap cannot be
    # closed by a dimension tolerance or a nearby endpoint.
    if any(len(neighbours) != 2 for neighbours in graph.values()):
        return 'svg_open_or_branching_cut_path'
    loops = 0
    while graph:
        loops += 1
        pending = [next(iter(graph))]
        while pending:
            pending.extend(graph.pop(pending.pop(), ()))
    if loops != expected_loops:
        return 'svg_cut_loop_count_mismatch'
    return None
