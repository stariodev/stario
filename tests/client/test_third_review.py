"""Defects found by the third review of the client (5.10.0 release, December 2026).

Each test failed on the reviewed commit (dce4dba).
"""

from __future__ import annotations

from stario.http.client import Request
from stario.http.client._models import Response
from stario.http.headers import Headers

# -- repr --------------------------------------------------------------------


def test_repr_hides_the_query_as_error_messages_do() -> None:
    request = Request("GET", "https://user:pw@api.example.com/v1/items?key=secret#top")
    response = Response(200, Headers(), request=request)
    for text in (repr(request), repr(response)):
        assert "secret" not in text
        assert "pw" not in text
        assert "top" not in text
        assert "api.example.com/v1/items" in text
    assert repr(response) == "<Response [200] https://***@api.example.com/v1/items>"
