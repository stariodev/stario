"""Request bodies (query pairs, JSON, forms, multipart) and the request argument types."""

from collections.abc import Mapping, Sequence
from os import urandom
from typing import Any
from urllib.parse import urlencode

from stario.http.headers import Headers
from stario.json import dumps_bytes as json_dumps_bytes
from stario_cython.exchange import freeze_code

type QueryScalar = str | int | float | bool
type QueryValue = QueryScalar | Sequence[QueryScalar]
type QueryParamInput = Mapping[str, QueryValue] | Sequence[tuple[str, QueryScalar]]
type HeaderMap = Mapping[str, str] | Headers
type CookieMap = Mapping[str, str]
type FormValue = str | int | float | bool
type FormData = (
    Mapping[str, FormValue | Sequence[FormValue]] | Sequence[tuple[str, FormValue]]
)
type FileValue = bytes | str | tuple[str, bytes | str] | tuple[str, bytes | str, str]
type FileData = Mapping[str, FileValue] | Sequence[tuple[str, FileValue]]


def expand_pairs(items: QueryParamInput | FormData) -> list[tuple[str, str]]:
    seq = items.items() if isinstance(items, Mapping) else items
    out: list[tuple[str, str]] = []
    for key, value in seq:
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            for v in value:
                sv = ("true" if v else "false") if isinstance(v, bool) else str(v)
                out.append((str(key), sv))
        else:
            v = value
            sv = ("true" if v else "false") if isinstance(v, bool) else str(v)
            out.append((str(key), sv))
    return out


def _check_part(what: str, value: str, *, crlf_ok: bool) -> None:
    """Refuse control characters that would end a part header line."""
    for ch in value:
        code = ord(ch)
        if (
            code < 0x20 and ch != "\t" and not (crlf_ok and ch in "\r\n")
        ) or code == 0x7F:
            raise ValueError(
                f"The multipart {what} {value!r} holds a control character; remove it."
            )


def _quote_disposition(value: str) -> str:
    # As browsers do (HTML multipart/form-data encoding): no backslash escapes.
    return value.replace('"', "%22").replace("\r", "%0D").replace("\n", "%0A")


def _encode_multipart(
    data: FormData | bytes | str | None,
    files: FileData,
) -> tuple[bytes, str]:
    if isinstance(data, (bytes, str)):
        raise ValueError(
            "Multipart requests accept mapping or sequence form `data` only."
        )

    # 128 random bits, as a UUID4 had 122; `uuid` is not loaded for them.
    boundary = f"stario-boundary-{urandom(16).hex()}"
    parts: list[bytes] = []

    if data is not None:
        for name, value in expand_pairs(data):
            _check_part("field name", name, crlf_ok=True)
            esc = _quote_disposition(name)
            disp = f'Content-Disposition: form-data; name="{esc}"'
            parts.extend(
                (
                    f"--{boundary}\r\n".encode("ascii"),
                    disp.encode("utf-8"),
                    b"\r\n\r\n",
                    value.encode("utf-8"),
                    b"\r\n",
                )
            )

    file_items = files.items() if isinstance(files, Mapping) else files

    for field_name, file_value in file_items:
        if isinstance(file_value, (bytes, str)):
            filename, payload, content_type = (
                field_name,
                file_value,
                "application/octet-stream",
            )
        elif len(file_value) == 2:
            filename, payload = file_value
            content_type = "application/octet-stream"
        else:
            filename, payload, content_type = file_value
        payload_bytes = (
            payload if isinstance(payload, bytes) else payload.encode("utf-8")
        )
        # CR and LF in names are written as %0D / %0A, as browsers do; any
        # other control character, and any at all in the content type, is
        # refused so no part header line can be added.
        _check_part("field name", field_name, crlf_ok=True)
        _check_part("filename", filename, crlf_ok=True)
        _check_part("content type", content_type, crlf_ok=False)
        esc = _quote_disposition(field_name)
        sf = _quote_disposition(filename)
        disp = f'Content-Disposition: form-data; name="{esc}"; filename="{sf}"'
        parts.extend(
            (
                f"--{boundary}\r\n".encode("ascii"),
                disp.encode("utf-8"),
                b"\r\n",
                f"Content-Type: {content_type}\r\n\r\n".encode(),
                payload_bytes,
                b"\r\n",
            )
        )

    parts.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def encode_request_body(
    *,
    json: Any | None,
    data: FormData | bytes | str | None,
    files: FileData | None,
    content: bytes | str | None,
) -> tuple[bytes, str | None]:
    if json is not None:
        return (
            json_dumps_bytes(json),
            "application/json; charset=utf-8",
        )
    if files is not None:
        return _encode_multipart(data, files)
    if isinstance(content, bytes):
        return content, None
    if isinstance(content, str):
        return content.encode("utf-8"), None
    if isinstance(data, bytes):
        return data, None
    if isinstance(data, str):
        return data.encode("utf-8"), "text/plain; charset=utf-8"
    if data is not None:
        return (
            urlencode(expand_pairs(data), doseq=True).encode("utf-8"),
            "application/x-www-form-urlencoded",
        )
    return b"", None


freeze_code(globals())
