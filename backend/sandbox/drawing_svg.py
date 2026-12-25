"""Deterministic millimetre SVG output, shared with the isolated verification worker."""
from xml.etree import ElementTree

from ezdxf.addons.drawing import Frontend, RenderContext, layout, svg


def visible_entities(document):
    context = RenderContext(document)
    return tuple(entity for entity in document.modelspace() if context.resolve_visible(entity))


def render_svg(document):
    backend = svg.SVGBackend()
    Frontend(RenderContext(document), backend).draw_layout(document.modelspace())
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
    page = layout.Page(bounds.size.x or minimum, bounds.size.y or minimum)
    rendered = backend.get_xml_root_element(page, settings=settings)
    if not any(node.tag == "path" and node.get("d") for node in rendered.iter()):
        raise ValueError("SVG export contains no drawable paths")
    # The backend records the originating DXF handle for every rendered
    # primitive. An entity on an off/frozen layer has no visible recording.
    visible = {prop.handle for _, prop, *_ in backend.player().recordings()
               if prop.color[:7].lower() != backend.background[:7].lower()
               and (len(prop.color) == 7 or int(prop.color[7:], 16) > 0)}
    return ElementTree.tostring(rendered, encoding="utf-8", xml_declaration=True), visible
