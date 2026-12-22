"""Read-only, paged lookup of a catalog measured in the pinned runtime."""
import json
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field


# Python bindings in sandbox/freecad_api.py. Document type namespaces (App::,
# Part::, ...) are stored verbatim and must not be rewritten as Python imports.
_API_ALIASES = {'App': 'FreeCAD', 'Gui': 'FreeCADGui'}


class ModuleNotMeasured(ValueError):
    """A valid lookup missed a module in an otherwise available catalog."""


class CapabilityQuery(BaseModel):
    model_config=ConfigDict(extra='forbid',frozen=True)
    category: Literal['api', 'command', 'workbench', 'object_type'] = 'api'
    module: str | None = Field(default=None, description=(
        "For api, use a Python module such as FreeCAD (App) or Part. Omit to list modules. "
        "For object_type, use the namespace before ::, such as App or PartDesign."
    ))
    symbol: str | None = None
    offset: int = Field(default=0,ge=0)
    limit: int = Field(default=8,ge=1,le=32)


@lru_cache(maxsize=1)
def _release_catalog(path: Path, inode: int, size: int, modified_ns: int):
    """Load once per release file. Callers receive copies of requested pages only."""
    catalog=json.loads(path.read_text(encoding='utf-8'))
    if catalog['freecad']!='26.3.0':
        raise ValueError('native API catalog runtime version mismatch')
    return catalog


def query_capabilities(query: CapabilityQuery):
    path = Path(__file__).with_name('api_catalog.json')
    if not path.is_file():
        raise ValueError('native API catalog has not been generated for this release')
    file = path.stat()
    catalog = _release_catalog(path, file.st_ino, file.st_size, file.st_mtime_ns)
    details = {}
    if query.category != 'api':
        if query.module is not None and query.category != 'object_type':
            raise ValueError('module filter applies only to API and object type queries')
        key = {'command':'registered_commands', 'workbench':'registered_workbenches',
               'object_type':'registered_object_types'}[query.category]
        if key not in catalog:
            raise ValueError('this capability category has not been probed in the release runtime')
        entries = [{'name': name, 'status': 'registered_unverified'} for name in catalog[key]]
        if query.module is not None:
            entries = [entry for entry in entries if entry['name'].partition('::')[0] == query.module]
        if query.symbol:
            entries = [entry for entry in entries if query.symbol.casefold() in entry['name'].casefold()]
    elif query.module is None:
        entries=[{k:v for k,v in m.items() if k!='symbols'} for m in catalog['modules']]
    else:
        name = _API_ALIASES.get(query.module, query.module)
        module = next((m for m in catalog['modules'] if m['module'] == name), None)
        if module is None:
            raise ModuleNotMeasured('module is absent from the measured native catalog')
        if name != query.module:
            details['resolved_module'] = name
        if module['status'] != 'importable_unverified':
            return {**deepcopy(module), **details, 'freecad': catalog['freecad']}
        entries = module['symbols']
        if query.symbol:
            symbol = query.symbol
            if name != query.module and symbol.startswith(query.module + '.'):
                symbol = name + symbol[len(query.module):]
            entries = [e for e in entries if symbol.casefold() in e['name'].casefold()]
            if not entries and query.offset == 0:
                # A registered document type is not a callable Python symbol.
                namespace = 'App' if name == 'FreeCAD' else name
                qualified = f"{namespace}::{query.symbol.removeprefix(namespace + '::')}"
                if qualified in catalog.get('registered_object_types', ()):
                    details['related_object_types'] = [{'name': qualified, 'status': 'registered_unverified'}]
    return {**details, 'category':query.category, 'offset':query.offset,
        'freecad':catalog['freecad'],'environment':'gui' if catalog['gui'] else 'headless',
        'functional_coverage':catalog['functional_coverage'],'total':len(entries),
        'entries':deepcopy(entries[query.offset:query.offset+query.limit]),
        'next_offset':query.offset+query.limit if query.offset+query.limit<len(entries) else None}
