# flatread's native core (rust/): the kernels a read spends its time in.
from typing import Any

# A body csv refuses: args are the message, the first line of the row refused (from 1), and why: "cut" inside a quoted
# cell, "misquoted", "unclosed" by its closing separator, or "wide", a row widening the grid past the body's bound; or
# "long", a body past 4 GiB, its row None.
class SplitError(ValueError): ...

# An SDMX message read_sdmx refuses: args are why ("root", "placed", "cut", ...) and what it found, for Sdmx to word.
class SdmxError(ValueError): ...

# A sheet's cell no reading takes, or a span past the bounds a sheet is read to: args are the message, and the cell's
# row (from 1), or None.
class SheetError(ValueError): ...

# A workbook open in calamine (rust/sheet.rs), read a sheet at a time: an .xlsx, or an .xls (BIFF5 or BIFF8).
class Workbook:
    def __init__(self, body: bytes, strings: int, inflated: int) -> None: ...
    @property
    def sheet_names(self) -> list[str]: ...
    def read(self, name: str, nulls: list[str], cells: int, columns: int) -> tuple[Stream, Stream, int, int]: ...

# The bound a CSV body is split to (rust/csv.rs's bound): its rows padded to the widest and each column counted as
# COLUMN_CELLS more, at most CELLS_A_BYTE cells a byte of the body, or FEWEST_CELLS. Cut and Noted, which spend
# CUT_COLUMN_CELLS and NOTED_COLUMN_CELLS on a column, hold their grids to it too, and a sheet's span is held to it of
# its workbook's bytes, a filled column costing SHEET_COLUMN_CELLS. The text a workbook's sheets hold, each cell's
# counted twice, is held to TEXT_A_BYTE bytes a byte of it, or FEWEST_TEXT (rust/csv.rs's text_bound).
CELLS_A_BYTE: int
FEWEST_CELLS: int
COLUMN_CELLS: int
CUT_COLUMN_CELLS: int
NOTED_COLUMN_CELLS: int
SHEET_COLUMN_CELLS: int
TEXT_A_BYTE: int
FEWEST_TEXT: int

# Arrow record batches of one schema, read once through the PyCapsule interface (pl.DataFrame(stream)).
class Stream:
    def __arrow_c_stream__(self, requested_schema: object | None = None) -> Any: ...  # noqa: ANN401 (a capsule)

def split_csv(
    body: bytes,
    separator: str,
    quote: str | None,
    strict: bool,
    closing: str | None = None,
    *,
    piece: int | None = None,
) -> Stream: ...
def split_fixed(frame: object, spans: list[tuple[int, int]]) -> Stream: ...
def type_plain(
    frame: object, fields: list[tuple[str, str, bool]], null_values: list[str], exact: bool
) -> tuple[Stream, list[str]]: ...
def read_moments(
    frame: object, formats: list[tuple[list[str], bool]], kind: str, end: bool, nulls: list[str] | None = None
) -> Stream | None: ...
def reads_moments(formats: list[tuple[list[str], bool]], kind: str) -> bool: ...
def read_sdmx(stream: object, spec: dict[str, object]) -> Stream: ...

# Why an .xls is refused before calamine opens it (rust/xls.rs), or None: its spans held to cells and columns.
def check_xls(body: bytes, cells: int, columns: int) -> str | None: ...
