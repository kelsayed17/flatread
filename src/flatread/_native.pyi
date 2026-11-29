# flatread's native core (rust/): the kernels a read spends its time in.
from typing import Any

# A body csv refuses: args are the message, the first line of the row refused (from 1), and why: "cut" inside a quoted
# cell, "misquoted", or "unclosed" by its closing separator.
class SplitError(ValueError): ...

# Arrow record batches of one schema, read once through the PyCapsule interface (pl.DataFrame(stream)).
class Stream:
    def __arrow_c_stream__(self, requested_schema: object | None = None) -> Any: ...  # noqa: ANN401 (a capsule)

def split_csv(body: bytes, separator: str, quote: str | None, strict: bool, closing: str | None = None) -> Stream: ...
def split_fixed(frame: object, spans: list[tuple[int, int]]) -> Stream: ...
def type_plain(
    frame: object, fields: list[tuple[str, str, bool]], null_values: list[str], exact: bool
) -> tuple[Stream, list[str]]: ...
def read_moments(
    frame: object, formats: list[tuple[list[str], bool]], kind: str, end: bool, nulls: list[str] | None = None
) -> Stream | None: ...
def reads_moments(formats: list[tuple[list[str], bool]], kind: str) -> bool: ...
