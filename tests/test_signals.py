"""Tests for Datastar signal parsing via `stario.datastar.read_signals`."""

from typing import Any, NotRequired, TypedDict, assert_type

import pytest

from stario.datastar import FileSignal, read_signals
from stario.exceptions import RequestBodyError
from tests.helpers import make_request


class TestReadSignals:
    async def test_returns_dict_for_valid_post_body(self):
        req = make_request(method="POST", body=b'{"name":"test","count":42}')

        result = await read_signals(req)

        assert result == {"name": "test", "count": 42}

    @pytest.mark.parametrize("method", ["GET", "HEAD"])
    async def test_reads_get_query_datastar_payload(self, method: str):
        # A GET route also answers HEAD, so HEAD reads the same signals.
        req = make_request(
            method=method, query={"datastar": '{"name":"test","count":42}'}
        )

        result = await read_signals(req)

        assert result == {"name": "test", "count": 42}

    async def test_delete_ignores_body_uses_query(self):
        req = make_request(
            method="DELETE",
            query={"datastar": '{"from":"query"}'},
            body=b'{"from":"body"}',
        )

        result = await read_signals(req)

        assert result == {"from": "query"}

    async def test_missing_payload_defaults_to_empty_dict(self):
        req = make_request(method="GET")

        result = await read_signals(req)

        assert result == {}

    async def test_invalid_json_raises_body_error_400(self):
        req = make_request(method="POST", body=b"{invalid")

        with pytest.raises(RequestBodyError, match="Invalid Datastar signals") as info:
            await read_signals(req)
        assert info.value.status_code == 400
        assert isinstance(info.value.__cause__, ValueError)

    @pytest.mark.parametrize("payload", [b"[1,2,3]", b"null", b'"text"', b"42"])
    async def test_non_object_json_raises_body_error_400(self, payload: bytes):
        req = make_request(method="POST", body=payload)

        with pytest.raises(RequestBodyError, match="Invalid Datastar signals") as info:
            await read_signals(req)
        assert info.value.status_code == 400

    async def test_max_size_limits_the_body(self):
        req = make_request(method="POST", body=b'{"n":1}')

        with pytest.raises(RequestBodyError) as info:
            await read_signals(req, max_size=3)
        assert info.value.status_code == 413
        assert await read_signals(req, max_size=7) == {"n": 1}

    async def test_deep_nesting_raises_body_error_400(self):
        # Past the decoder's depth cap stdlib json raises RecursionError, not
        # ValueError; it must still map to a 400, not a 500.
        req = make_request(method="POST", body=b"[" * 100_000 + b"]" * 100_000)

        with pytest.raises(RequestBodyError, match="Invalid Datastar signals"):
            await read_signals(req)

    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "QUERY"])
    async def test_write_methods_use_body_not_query(self, method: str):
        req = make_request(
            method=method,
            query={"datastar": '{"from":"query"}'},
            body=b'{"from":"body"}',
        )

        result = await read_signals(req)

        assert result == {"from": "body"}


class Counter(TypedDict):
    n: int
    step: NotRequired[int]


class Form(TypedDict):
    title: str
    price: float
    done: bool
    note: str | None
    tags: list[str]
    file: NotRequired[FileSignal]


class TestReadSignalsSchema:
    async def test_no_schema_types_a_plain_dict(self):
        req = make_request(method="POST", body=b'{"n":1}')

        sig = await read_signals(req)

        assert_type(sig, dict[str, Any])

    async def test_typeddict_schema_types_the_result(self):
        req = make_request(method="POST", body=b'{"n":1,"extra":true}')

        sig = await read_signals(req, Counter)

        assert_type(sig, Counter)
        # Unknown keys pass through; the value is the parsed dict.
        assert sig == {"n": 1, "extra": True}
        assert sig.get("step", 1) == 1

    async def test_schema_works_with_get_query_and_max_size(self):
        req = make_request(method="GET", query={"datastar": '{"n":2,"step":3}'})

        sig = await read_signals(req, Counter, max_size=100)

        assert sig["n"] + sig.get("step", 1) == 5

    async def test_missing_required_key_raises_400(self):
        req = make_request(method="POST", body=b'{"step":1}')

        with pytest.raises(
            RequestBodyError, match="Missing Datastar signals: n"
        ) as info:
            await read_signals(req, Counter)
        assert info.value.status_code == 400

    async def test_empty_payload_is_missing_required_keys(self):
        req = make_request(method="GET")

        with pytest.raises(RequestBodyError, match="Missing Datastar signals: n"):
            await read_signals(req, Counter)

    @pytest.mark.parametrize(
        "body",
        [
            b'{"n":"5"}',
            b'{"n":true}',
            b'{"n":1.5}',
            b'{"n":null}',
            b'{"n":1,"step":"2"}',
        ],
    )
    async def test_wrong_scalar_type_raises_400(self, body: bytes):
        req = make_request(method="POST", body=body)

        with pytest.raises(RequestBodyError, match="Invalid Datastar signal") as info:
            await read_signals(req, Counter)
        assert info.value.status_code == 400

    async def test_int_passes_for_float_and_containers_are_not_checked(self):
        body = b'{"title":"a","price":5,"done":false,"note":null,"tags":[1],"file":7}'

        sig = await read_signals(make_request(method="POST", body=body), Form)

        assert sig == {
            "title": "a",
            "price": 5,
            "done": False,
            "note": None,
            "tags": [1],
            "file": 7,
        }

    @pytest.mark.parametrize(
        ("key", "body"),
        [
            ("price", b'{"title":"a","price":true,"done":false,"note":null,"tags":[]}'),
            ("done", b'{"title":"a","price":1,"done":0,"note":null,"tags":[]}'),
            ("note", b'{"title":"a","price":1,"done":false,"note":3,"tags":[]}'),
            ("title", b'{"title":null,"price":1,"done":false,"note":null,"tags":[]}'),
        ],
    )
    async def test_scalar_rules_reject_other_json_types(self, key: str, body: bytes):
        with pytest.raises(RequestBodyError, match=f"Invalid Datastar signal: {key}"):
            await read_signals(make_request(method="POST", body=body), Form)

    @pytest.mark.parametrize("schema", [dict, int, object])
    async def test_non_typeddict_schema_raises_type_error(self, schema: type):
        req = make_request(method="POST", body=b'{"n":1}')

        with pytest.raises(TypeError, match="must be a TypedDict class"):
            await read_signals(req, schema)
