"""Zips for the tests: written whole, or as a stream zipfile cannot seek back in; and zips zipfile refuses to read."""

import io
import struct
import typing
import zipfile
from typing import override

if typing.TYPE_CHECKING:
    from collections.abc import Callable

if typing.TYPE_CHECKING:
    from collections.abc import AsyncIterator


class _Unseekable(io.BytesIO):
    """A stream zipfile cannot seek back in, so it writes each member's CRC and sizes in a data descriptor."""

    @override
    def seekable(self) -> bool:
        return False

    @override
    def tell(self) -> int:
        raise io.UnsupportedOperation  # zipfile asks tell(), not seekable(), whether it may seek back

    @override
    def seek(self, offset: int, whence: int = 0) -> int:
        raise io.UnsupportedOperation


def zipped(*members: tuple[str, bytes, int], described: bool = False, zip64: bool = False) -> bytes:
    """Zip *members*, each a name, its bytes and its method; *described*, each with a data descriptor after it.

    A deflated member *described* is streamed (``open(..., "w")``) so its header states no sizes, only its descriptor.
    With *zip64*, each member is streamed with a zip64 record, as one past 4 GiB is.
    """
    out = _Unseekable() if described else io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, data, method in members:
            if zip64 or (described and method == zipfile.ZIP_DEFLATED):  # streamed: its header states no sizes
                info = zipfile.ZipInfo(name)
                info.compress_type = method
                with archive.open(info, "w", force_zip64=zip64) as member:
                    member.write(data)
            else:
                archive.writestr(name, data, compress_type=method)
    body = out.getvalue()
    assert not described or b"PK\x07\x08" in body  # the helper wrote the descriptors its tests read
    return body


async def chunked(body: bytes, size: int) -> AsyncIterator[bytes]:
    """Yield *body* as a download would, *size* bytes at a time, an empty chunk (which is no end) before each."""
    for at in range(0, len(body), size):
        yield b""
        yield body[at : at + size]


def damaged(body: bytes, at: int, value: bytes) -> bytes:
    """Return *body* with *value* written over its bytes from *at*."""
    return body[:at] + value + body[at + len(value) :]


_ROWS = b"a\n" + b"1\n" * 200


def _written(*members: tuple[str, bytes], method: int = zipfile.ZIP_DEFLATED) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, data in members:
            archive.writestr(name, data, compress_type=method)
    return out.getvalue()


def _patched(body: bytes, local: int, central: int, value: Callable[[int], int]) -> bytes:
    """Return *body* with the 2-byte field at *local* in its local header and *central* in its central one changed."""
    patched = bytearray(body)
    for signature, at in ((b"PK\x03\x04", local), (b"PK\x01\x02", central)):
        where = patched.find(signature) + at
        struct.pack_into("<H", patched, where, value(struct.unpack_from("<H", patched, where)[0]))
    return bytes(patched)


def _bad_name() -> bytes:
    body = _patched(_written(("xx.csv", _ROWS)), 6, 8, lambda flags: flags | 0x800)  # its name UTF-8, by its flags
    return body.replace(b"xx.csv", b"\xff\xfe.csv")


def _damaged_stream(method: int) -> bytes:
    body = bytearray(_written(("x.csv", _ROWS * 50), method=method))
    at = body.find(b"PK\x03\x04") + 30 + len("x.csv") + 9
    body[at : at + 6] = b"\x00" * 6
    return bytes(body)


def _offset_past_its_start() -> bytes:
    body = bytearray(_written(("x.csv", _ROWS)))
    end = body.find(b"PK\x05\x06")
    struct.pack_into("<I", body, end + 16, 0x7FFFFFFF)  # the central directory stated far past where it sits
    return bytes(body)


HOSTILE = {
    "a name not its flag's UTF-8": _bad_name(),
    "an encrypted member": _patched(_written(("x.csv", _ROWS)), 6, 8, lambda flags: flags | 1),
    "method 6, which zipfile lacks": _patched(_written(("x.csv", _ROWS)), 8, 10, lambda _: 6),
    "a damaged bzip2 stream": _damaged_stream(zipfile.ZIP_BZIP2),
    "a damaged LZMA stream": _damaged_stream(zipfile.ZIP_LZMA),
    "a header offset before the body": _offset_past_its_start(),
}
