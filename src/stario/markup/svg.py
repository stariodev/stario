"""
SVG tag factories (PascalCase Python names; element names follow SVG).

Import from the markup namespace:

    from stario.markup import svg

Then e.g. `svg.Circle(...)`. Attribute and child rules match HTML tags (same
`Tag` implementation). SVG uses camelCase attribute names (`viewBox`,
`stdDeviation`) and literal colon keys (`"xlink:href"`). For standalone SVG
documents, set `xmlns` on the root `svg.Svg` element.

Tags are constructed lazily on first attribute access so apps that render
only `<svg><path/></svg>` do not allocate and immortalize 70 SVG tag objects.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

from .tag import EmptyMode
from .tag import Tag as _Tag

if TYPE_CHECKING:
    Svg: _Tag
    G: _Tag
    Defs: _Tag
    Symbol: _Tag
    Use: _Tag
    Marker: _Tag
    Mask: _Tag
    ClipPath: _Tag
    Pattern: _Tag
    LinearGradient: _Tag
    RadialGradient: _Tag
    Stop: _Tag
    Filter: _Tag
    ForeignObject: _Tag
    Switch: _Tag
    View: _Tag
    Path: _Tag
    Rect: _Tag
    Circle: _Tag
    Ellipse: _Tag
    Line: _Tag
    Polyline: _Tag
    Polygon: _Tag
    Image: _Tag
    Text: _Tag
    TextPath: _Tag
    Tspan: _Tag
    Title: _Tag
    Desc: _Tag
    Metadata: _Tag
    Animate: _Tag
    AnimateMotion: _Tag
    AnimateTransform: _Tag
    Set: _Tag
    Mpath: _Tag
    Discard: _Tag
    A: _Tag
    Mesh: _Tag
    MeshGradient: _Tag
    MeshRow: _Tag
    MeshPatch: _Tag
    Hatch: _Tag
    Hatchpath: _Tag
    FeBlend: _Tag
    FeColorMatrix: _Tag
    FeComponentTransfer: _Tag
    FeComposite: _Tag
    FeConvolveMatrix: _Tag
    FeDiffuseLighting: _Tag
    FeDisplacementMap: _Tag
    FeDistantLight: _Tag
    FeDropShadow: _Tag
    FeFlood: _Tag
    FeFuncA: _Tag
    FeFuncB: _Tag
    FeFuncG: _Tag
    FeFuncR: _Tag
    FeGaussianBlur: _Tag
    FeImage: _Tag
    FeMerge: _Tag
    FeMergeNode: _Tag
    FeMorphology: _Tag
    FeOffset: _Tag
    FePointLight: _Tag
    FeSpecularLighting: _Tag
    FeSpotLight: _Tag
    FeTile: _Tag
    FeTurbulence: _Tag
    Script: _Tag
    Style: _Tag

_SC: EmptyMode = "self_closing_when_empty"

_SPECS: dict[str, tuple[str, EmptyMode]] = {
    # root / structure
    "Svg": ("svg", "normal"),
    "G": ("g", "normal"),
    "Defs": ("defs", "normal"),
    "Symbol": ("symbol", "normal"),
    "Use": ("use", _SC),
    "Marker": ("marker", "normal"),
    "Mask": ("mask", "normal"),
    "ClipPath": ("clipPath", "normal"),
    "Pattern": ("pattern", "normal"),
    "LinearGradient": ("linearGradient", "normal"),
    "RadialGradient": ("radialGradient", "normal"),
    "Stop": ("stop", _SC),
    "Filter": ("filter", "normal"),
    "ForeignObject": ("foreignObject", "normal"),
    "Switch": ("switch", "normal"),
    "View": ("view", "normal"),
    # shapes
    "Path": ("path", _SC),
    "Rect": ("rect", _SC),
    "Circle": ("circle", _SC),
    "Ellipse": ("ellipse", _SC),
    "Line": ("line", _SC),
    "Polyline": ("polyline", _SC),
    "Polygon": ("polygon", _SC),
    "Image": ("image", _SC),
    # text
    "Text": ("text", "normal"),
    "TextPath": ("textPath", "normal"),
    "Tspan": ("tspan", "normal"),
    # metadata / descriptive
    "Title": ("title", "normal"),
    "Desc": ("desc", "normal"),
    "Metadata": ("metadata", "normal"),
    # animation
    "Animate": ("animate", _SC),
    "AnimateMotion": ("animateMotion", _SC),
    "AnimateTransform": ("animateTransform", _SC),
    "Set": ("set", _SC),
    "Mpath": ("mpath", _SC),
    "Discard": ("discard", _SC),
    # linking
    "A": ("a", "normal"),
    # SVG2 mesh / hatch
    "Mesh": ("mesh", _SC),
    "MeshGradient": ("meshgradient", "normal"),
    "MeshRow": ("meshrow", "normal"),
    "MeshPatch": ("meshpatch", "normal"),
    "Hatch": ("hatch", "normal"),
    "Hatchpath": ("hatchpath", _SC),
    # filter primitives
    "FeBlend": ("feBlend", _SC),
    "FeColorMatrix": ("feColorMatrix", _SC),
    "FeComponentTransfer": ("feComponentTransfer", "normal"),
    "FeComposite": ("feComposite", _SC),
    "FeConvolveMatrix": ("feConvolveMatrix", _SC),
    "FeDiffuseLighting": ("feDiffuseLighting", "normal"),
    "FeDisplacementMap": ("feDisplacementMap", _SC),
    "FeDistantLight": ("feDistantLight", _SC),
    "FeDropShadow": ("feDropShadow", _SC),
    "FeFlood": ("feFlood", _SC),
    "FeFuncA": ("feFuncA", _SC),
    "FeFuncB": ("feFuncB", _SC),
    "FeFuncG": ("feFuncG", _SC),
    "FeFuncR": ("feFuncR", _SC),
    "FeGaussianBlur": ("feGaussianBlur", _SC),
    "FeImage": ("feImage", _SC),
    "FeMerge": ("feMerge", "normal"),
    "FeMergeNode": ("feMergeNode", _SC),
    "FeMorphology": ("feMorphology", _SC),
    "FeOffset": ("feOffset", _SC),
    "FePointLight": ("fePointLight", _SC),
    "FeSpecularLighting": ("feSpecularLighting", "normal"),
    "FeSpotLight": ("feSpotLight", _SC),
    "FeTile": ("feTile", _SC),
    "FeTurbulence": ("feTurbulence", _SC),
    # misc
    "Script": ("script", "normal"),
    "Style": ("style", "normal"),
}

_LOCK = threading.Lock()


def __getattr__(name: str) -> _Tag:
    spec = _SPECS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    with _LOCK:
        ns = globals()
        existing = ns.get(name)
        if existing is not None:
            return existing
        tag_name, empty_mode = spec
        tag = _Tag(tag_name, empty=empty_mode)
        ns[name] = tag
        return tag


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_SPECS))


__all__ = sorted(_SPECS)
