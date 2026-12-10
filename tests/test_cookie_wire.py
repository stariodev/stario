"""One cookie wire format: `_cookie_wire` is SimpleCookie's, byte for byte.

The server's `Set-Cookie` writer and the client's `Cookie` header both use
`stario._cookie_wire.cookie_pair`. The property tests compare it with
`http.cookies.SimpleCookie`; the literals were written by the 5.9.0
`stario.cookies.set_cookie` (the PyPI wheel, run in a throwaway
environment), so a change of output shows here.
"""

import http.cookies
import string
import sys
from datetime import UTC, datetime
from typing import Any

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from stario import cookies
from stario._cookie_wire import (
    LEGAL_CHARS,
    RESERVED,
    CookieError,
    cookie_pair,
    is_legal,
)
from stario.exceptions import StarioError
from stario.http.client._cookies import _pair, serialize_cookie_header

# What this Python's Morsel reserves; 3.12 and 3.13 lack `partitioned`.
MORSEL_RESERVED = frozenset(http.cookies.Morsel._reserved)  # type: ignore[attr-defined]

TRICKY = ";, \"\\'\t\n\r\x00\x1f\x7f\x80\xe9\xff\u0100\u20ac\U0001f600=()/<>?@[]{}ab1~:"
NAMES = st.one_of(
    st.text(),
    st.text(alphabet=LEGAL_CHARS + ' ;,="\u00e9', max_size=12),
    st.sampled_from([*sorted(RESERVED), "Path", "MAX-AGE", "HttpOnly", "sid", ""]),
)
VALUES = st.one_of(
    st.text(),
    st.text(alphabet=st.characters(min_codepoint=0, max_codepoint=0xFF)),
    st.text(alphabet=TRICKY),
)


def simple_cookie(name: str, value: object, **attributes: Any) -> str:
    """What `SimpleCookie` writes for one cookie; raises `CookieError`.

    A control character in the value raises, as on Python 3.14.6 (3.14.0's
    SimpleCookie quotes it as octal): the client refuses it on every
    version, so the oracle does too. The same for a cookie named
    `Partitioned`: a Morsel attribute from Python 3.14, reserved by stario
    (as in 5.9) on every version.
    """
    if has_control(str(value)):
        raise CookieError("Control characters are not allowed in cookies")
    if name.lower() in RESERVED - MORSEL_RESERVED:
        raise CookieError(f"Attempt to set a reserved key {name!r}")
    jar = http.cookies.SimpleCookie()
    jar[name] = value  # type: ignore[assignment]
    for key, attribute in attributes.items():
        jar[name][key] = attribute
    return jar[name].OutputString()


def outcome(call: Any) -> str:
    try:
        return call()
    except CookieError as exc:
        return f"CookieError: {exc}"


def test_the_reserved_names_are_morsels() -> None:
    if sys.version_info >= (3, 14):
        assert MORSEL_RESERVED == RESERVED
    else:  # `partitioned` became a Morsel attribute in 3.14
        assert RESERVED - {"partitioned"} == MORSEL_RESERVED
    legal = string.ascii_letters + string.digits + "!#$%&'*+-.^_`|~:"
    assert set(LEGAL_CHARS) == set(legal)


def test_every_code_point_to_0xff_quotes_as_simplecookie_does() -> None:
    for cp in range(256):
        for value in (chr(cp), f"a{chr(cp)}b", chr(cp) * 3):
            if has_control(value):
                with pytest.raises(CookieError, match="Control characters"):
                    cookie_pair("k", value)
                continue
            assert cookie_pair("k", value) == simple_cookie("k", value), hex(cp)
    assert cookie_pair("k", "\u0100") == simple_cookie("k", "\u0100")


@given(NAMES, VALUES)
def test_cookie_pair_is_simplecookie_output_or_its_error(name: str, value: str) -> None:
    if has_control(name) or has_control(value):
        # Refused either way; which message comes first differs between
        # Python patch releases, so only the refusal is compared.
        with pytest.raises(CookieError):
            cookie_pair(name, value)
        return
    assert outcome(lambda: cookie_pair(name, value)) == outcome(
        lambda: simple_cookie(name, value)
    )


@given(st.one_of(st.integers(), st.none(), st.booleans(), st.floats(allow_nan=False)))
def test_a_value_that_is_not_text_is_str_of_it(value: object) -> None:
    assert cookie_pair("k", value) == simple_cookie("k", value)


@given(st.dictionaries(NAMES, VALUES, max_size=4))
def test_the_client_cookie_header_is_simplecookie_output(jar: dict[str, str]) -> None:
    try:
        got = serialize_cookie_header(jar)
    except StarioError:
        got = "error"
    try:
        want = "; ".join(simple_cookie(n, v) for n, v in jar.items())
    except CookieError:
        want = "error"
    assert got == want
    for name, value in jar.items():
        try:
            assert _pair(name, value) == simple_cookie(name, value)
        except StarioError:
            with pytest.raises(CookieError):
                simple_cookie(name, value)


class _Headers:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def add(self, key: str, value: str) -> None:
        assert key == "set-cookie"
        self.lines.append(value)


class _Writer:
    def __init__(self) -> None:
        self.headers = _Headers()


def written(name: str, value: str, **kwargs: Any) -> str:
    w: Any = _Writer()
    try:
        cookies.set_cookie(w, name, value, **kwargs)
    except StarioError:
        return "error"
    return w.headers.lines[0]


def has_control(text: str) -> bool:
    return any(c <= "\x1f" or c == "\x7f" for c in text)


ATTRIBUTE_TEXT = st.text(
    alphabet=st.characters(
        blacklist_characters=";,", min_codepoint=0x20, max_codepoint=0x7E
    ),
    max_size=10,
).filter(lambda t: t == t.strip())


@given(
    name=NAMES,
    value=VALUES,
    max_age=st.none() | st.integers(min_value=-5, max_value=10**10),
    expires=st.none() | ATTRIBUTE_TEXT,
    path=ATTRIBUTE_TEXT,
    domain=st.none() | ATTRIBUTE_TEXT,
    secure=st.booleans(),
    httponly=st.booleans(),
    samesite=st.sampled_from([None, "lax", "strict", "none", "Lax", "NONE"]),
)
def test_set_cookie_is_simplecookie_output_with_every_attribute(
    name: str,
    value: str,
    max_age: int | None,
    expires: str | None,
    path: str,
    domain: str | None,
    secure: bool,
    httponly: bool,
    samesite: str | None,
) -> None:
    assume(not name.lower().startswith(("__host-", "__secure-")))
    secure = secure or (samesite is not None and samesite.lower() == "none")
    attributes: dict[str, Any] = {}
    if max_age is not None:
        attributes["max-age"] = str(max_age)
    if expires is not None:
        attributes["expires"] = expires
    attributes["path"] = path
    attributes["domain"] = domain or ""
    attributes["samesite"] = samesite or ""
    if secure:
        attributes["secure"] = True
    if httponly:
        attributes["httponly"] = True
    try:
        want = simple_cookie(name, value, **attributes)
        if has_control(value) or has_control(want):
            want = "error"  # the server also refuses control characters
    except CookieError:
        want = "error"
    got = written(
        name,
        value,
        max_age=max_age,
        expires=expires,
        path=path,
        domain=domain,
        secure=secure,
        httponly=httponly,
        samesite=samesite,
    )
    assert got == want


# Written by `stario.cookies.set_cookie` of stario 5.9.0; "error" is a
# `StarioError`. An `expires` of "20..." stands for a `datetime` in UTC.
FIVE_NINE_LINES = [
    ("sid", "abc", {}, "sid=abc; HttpOnly; Path=/; SameSite=lax"),
    ("sid", "a b", {}, 'sid="a b"; HttpOnly; Path=/; SameSite=lax'),
    ("sid", "a;b,c", {}, 'sid="a\\073b\\054c"; HttpOnly; Path=/; SameSite=lax'),
    (
        "sid",
        'q"uote\\back',
        {},
        'sid="q\\"uote\\\\back"; HttpOnly; Path=/; SameSite=lax',
    ),
    (
        "sid",
        "café ÿ\x80",
        {},
        'sid="caf\\351 \\377\\200"; HttpOnly; Path=/; SameSite=lax',
    ),
    ("sid", "tab\there", {}, "error"),
    ("sid", "", {}, 'sid=""; HttpOnly; Path=/; SameSite=lax'),
    (
        "sid",
        "x",
        {
            "max_age": 3600,
            "path": "/app",
            "domain": "example.com",
            "secure": True,
            "httponly": False,
            "samesite": "strict",
        },
        "sid=x; Domain=example.com; Max-Age=3600; Path=/app; SameSite=strict; Secure",
    ),
    (
        "sid",
        "x",
        {"samesite": "none"},
        "sid=x; HttpOnly; Path=/; SameSite=none; Secure",
    ),
    ("sid", "x", {"samesite": None, "httponly": False, "path": ""}, "sid=x"),
    (
        "sid",
        "x",
        {"expires": 0},
        "sid=x; expires=Thu, 01 Jan 1970 00:00:00 GMT; HttpOnly; Path=/; SameSite=lax",
    ),
    (
        "sid",
        "x",
        {"expires": "2030-01-02T03:04:05+00:00"},
        "sid=x; expires=Wed, 02 Jan 2030 03:04:05 GMT; HttpOnly; Path=/; SameSite=lax",
    ),
    (
        "sid",
        "x",
        {"expires": "Wed, 01 Jan 2031 00:00:00 GMT"},
        "sid=x; expires=Wed, 01 Jan 2031 00:00:00 GMT; HttpOnly; Path=/; SameSite=lax",
    ),
    (
        "__Host-sid",
        "x",
        {"secure": True},
        "__Host-sid=x; HttpOnly; Path=/; SameSite=lax; Secure",
    ),
    (
        "a.b-c_d~e",
        "()/<=>?@[]{}",
        {},
        'a.b-c_d~e="()/<=>?@[]{}"; HttpOnly; Path=/; SameSite=lax',
    ),
    ("sid", "\x7f", {}, "error"),
    ("sid", "\x00", {}, "error"),
    ("bad name", "x", {}, "error"),
    ("path", "x", {}, "error"),
    ("Max-Age", "x", {}, "error"),
    ("sid", "x", {"max_age": 0}, "sid=x; HttpOnly; Max-Age=0; Path=/; SameSite=lax"),
]


def _kwargs(raw: dict[str, Any]) -> dict[str, Any]:
    kwargs = dict(raw)
    expires = kwargs.get("expires")
    if isinstance(expires, str) and expires.startswith("20") and "T" in expires:
        kwargs["expires"] = datetime.fromisoformat(expires).astimezone(UTC)
    return kwargs


@pytest.mark.parametrize(("name", "value", "kwargs", "line"), FIVE_NINE_LINES)
def test_set_cookie_writes_the_5_9_0_line(
    name: str, value: str, kwargs: dict[str, Any], line: str
) -> None:
    assert written(name, value, **_kwargs(kwargs)) == line


def test_delete_cookie_writes_the_5_9_0_line() -> None:
    w: Any = _Writer()
    cookies.delete_cookie(w, "sid", path="/app", secure=True)
    assert w.headers.lines == [
        'sid=""; HttpOnly; Max-Age=0; Path=/app; SameSite=lax; Secure'
    ]


def test_the_cookie_wire_module_is_light() -> None:
    import subprocess
    import sys

    code = (
        "import sys; import stario._cookie_wire;"
        "print(sorted(m for m in ('hashlib', 'hmac', 'stario.cookies',"
        " 'stario.http.writer') if m in sys.modules))"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert done.stdout.strip() == "[]"


def test_morsels_from_lines_is_still_public_in_stario_cookies() -> None:
    found = list(cookies.morsels_from_lines(["a=1; Path=/", "", "bad line"]))
    assert [name for name, _ in found] == ["a"]
    assert is_legal("abc")
    assert not is_legal("a b")
