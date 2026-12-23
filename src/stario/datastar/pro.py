"""Datastar Pro attribute and action helpers.

The free Datastar bundle ignores these attributes and actions. Import from
`stario.datastar.pro` when your app loads the Datastar Pro bundle:

```python
from stario.datastar import pro

h.Div(pro.persist(include=["draft"]), pro.animate("$x"))
```
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal, cast

from stario.datastar.actions import _js_number
from stario.datastar.attributes import (
    DatastarAttributes,
    _code,
    _timing,
    _validate_modifier,
)
from stario.datastar.format import (
    Debounce,
    Duration,
    FilterValue,
    SignalValue,
    Throttle,
    literal,
    signal_attr_key,
    string_literal,
    throttle_to_string,
)
from stario.exceptions import StarioError
from stario.markup.escape import escape_attribute_value as escape_attr
from stario.markup.types import Attrs

IntlType = Literal[
    "datetime", "number", "pluralRules", "relativeTime", "list", "displayNames"
]
_SCROLL_BEHAVIORS = frozenset(("smooth", "instant", "auto"))
_SCROLL_ALIGNS = frozenset(("start", "center", "end", "nearest"))


class DatastarProAttributes(DatastarAttributes):
    """Datastar attribute builder with Datastar Pro attributes."""

    __slots__ = ()

    def animate(self, expression: str) -> Attrs:
        """Animate element attributes over time. **Datastar Pro.**"""
        return self._expr("animate", expression)

    def custom_validity(self, expression: str) -> Attrs:
        """Set a custom validity message. **Datastar Pro.**"""
        return self._expr("custom-validity", expression)

    def match_media(self, signal_name: str, expression: str) -> Attrs:
        """Sync a signal with `matchMedia`. **Datastar Pro.**"""
        return Attrs(
            f' {self.prefix}match-media:{signal_attr_key(signal_name)}="'
            f'{escape_attr(expression)}"'
        )

    def on_raf(
        self,
        *statements: str,
        throttle: Duration | Throttle | None = None,
    ) -> Attrs:
        """Run statements on every animation frame. **Datastar Pro.**"""
        expression = _code("on_raf", statements)
        if throttle is not None:
            return Attrs(
                f' {self.prefix}on-raf__{throttle_to_string(throttle)}="'
                f'{escape_attr(expression)}"'
            )
        return self._expr("on-raf", expression)

    def on_resize(
        self,
        *statements: str,
        debounce: Duration | Debounce | None = None,
        throttle: Duration | Throttle | None = None,
    ) -> Attrs:
        """React to element resize. **Datastar Pro.**"""
        expression = _code("on_resize", statements)
        key = self._mod_key("on-resize", _timing(None, debounce, throttle))
        return Attrs(f' {key}="{escape_attr(expression)}"')

    def persist(
        self,
        *,
        include: FilterValue | None = None,
        exclude: FilterValue | None = None,
        storage_key: str | None = None,
        session: bool = False,
    ) -> Attrs:
        """Persist signals. **Datastar Pro.**"""
        if storage_key is not None:
            _validate_modifier(
                "persist", "storage_key", storage_key, reject_uppercase=True
            )
        key = (
            self.prefix + "persist"
            if storage_key is None
            else f"{self.prefix}persist:{storage_key}"
        )
        if session:
            key += "__session"
        return self._filter_attr(key, include, exclude)

    def query_string(
        self,
        *,
        include: FilterValue | None = None,
        exclude: FilterValue | None = None,
        filter_empty: bool = False,
        history: bool = False,
    ) -> Attrs:
        """Sync signals with the URL. **Datastar Pro.**"""
        modifiers: list[str] = []
        if filter_empty:
            modifiers.append("filter")
        if history:
            modifiers.append("history")
        return self._filter_attr(
            self._mod_key("query-string", modifiers), include, exclude
        )

    def replace_url(self, expression: str) -> Attrs:
        """Replace the current browser URL. **Datastar Pro.**"""
        return self._expr("replace-url", expression)

    def scroll_into_view(
        self,
        *,
        behavior: Literal["smooth", "instant", "auto"] | None = None,
        horizontal: Literal["start", "center", "end", "nearest"] | None = None,
        vertical: Literal["start", "center", "end", "nearest"] | None = None,
        focus: bool = False,
    ) -> Attrs:
        """Scroll this element into view. **Datastar Pro.**"""
        modifiers: list[str] = []
        if behavior is not None:
            if type(behavior) is not str or behavior not in _SCROLL_BEHAVIORS:
                raise StarioError(
                    f"Invalid scroll_into_view behavior: {behavior!r}",
                    context={"behavior": repr(behavior)[:100]},
                    help_text="Use 'smooth', 'instant', or 'auto'.",
                )
            modifiers.append(behavior)
        if horizontal is not None:
            if type(horizontal) is not str or horizontal not in _SCROLL_ALIGNS:
                raise StarioError(
                    f"Invalid scroll_into_view horizontal alignment: {horizontal!r}",
                    context={"horizontal": repr(horizontal)[:100]},
                    help_text="Use 'start', 'center', 'end', or 'nearest'.",
                )
            modifiers.append("h" + horizontal)
        if vertical is not None:
            if type(vertical) is not str or vertical not in _SCROLL_ALIGNS:
                raise StarioError(
                    f"Invalid scroll_into_view vertical alignment: {vertical!r}",
                    context={"vertical": repr(vertical)[:100]},
                    help_text="Use 'start', 'center', 'end', or 'nearest'.",
                )
            modifiers.append("v" + vertical)
        if focus:
            modifiers.append("focus")
        return Attrs(f" {self._mod_key('scroll-into-view', modifiers)}")

    def view_transition(self, expression: str) -> Attrs:
        """Set `view-transition-name`. **Datastar Pro.**"""
        return self._expr("view-transition", expression)


def clipboard(text: str, is_base64: bool = False) -> str:
    """Build `@clipboard(...)`. **Datastar Pro.**"""
    if is_base64:
        return f"@clipboard({string_literal(text)}, true)"
    return f"@clipboard({string_literal(text)})"


def intl(
    type: IntlType | str,
    value: str,
    options: Mapping[str, Any] | None = None,
    locale: str | list[str] | None = None,
) -> str:
    """Build `@intl(...)`. **Datastar Pro.**"""
    intl_type = type
    action = f"@intl({string_literal(str(intl_type))}, {value}"
    if options is not None:
        if not isinstance(options, Mapping):
            raise StarioError(
                f"intl() options must be a mapping, not {options.__class__.__name__}",
                context={"options": repr(options)[:100]},
            )
        action += f", {literal(cast(SignalValue, options))}"
    elif locale is not None:
        action += ", undefined"
    if locale is not None:
        if isinstance(locale, str):
            action += f", {string_literal(locale)}"
        else:
            action += ", [" + ", ".join(string_literal(item) for item in locale) + "]"
    return action + ")"


def fit(
    v: str,
    old_min: float,
    old_max: float,
    new_min: float,
    new_max: float,
    should_clamp: bool = False,
    should_round: bool = False,
) -> str:
    """Build `@fit(...)` to remap a numeric expression. **Datastar Pro.**"""
    bounds = ", ".join(
        _js_number(name, value)
        for name, value in (
            ("old_min", old_min),
            ("old_max", old_max),
            ("new_min", new_min),
            ("new_max", new_max),
        )
    )
    return (
        f"@fit({v}, {bounds}, "
        f"{'true' if should_clamp else 'false'}, "
        f"{'true' if should_round else 'false'})"
    )


data = DatastarProAttributes()

animate = data.animate
custom_validity = data.custom_validity
match_media = data.match_media
on_raf = data.on_raf
on_resize = data.on_resize
persist = data.persist
query_string = data.query_string
replace_url = data.replace_url
scroll_into_view = data.scroll_into_view
view_transition = data.view_transition

__all__ = [
    "DatastarProAttributes",
    "IntlType",
    "animate",
    "clipboard",
    "custom_validity",
    "data",
    "fit",
    "intl",
    "match_media",
    "on_raf",
    "on_resize",
    "persist",
    "query_string",
    "replace_url",
    "scroll_into_view",
    "view_transition",
]
