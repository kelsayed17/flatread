"""Zips for the tests of a zip read forward as it arrives: written whole, or as a stream zipfile cannot seek back in."""

import io
import typing
import zipfile
from typing import override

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
