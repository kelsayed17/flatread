# flatread

Read a publisher's files into typed rows, exactly, or fail loudly.

Exchanges, regulators and statistics agencies publish data as CSV and pipe files, Excel workbooks, fixed-width text,
print reports, XML, HTML pages, PDFs and SDMX messages, often inside a zip or in a legacy encoding. Their files carry
preambles and trailers, titled tables, carried-down cells, thousands separators, tokens like `.` or `ND` for a missing
value, and headers that change without notice. flatread reads each one strictly: every cell is its value, one of its
column's missing-value tokens, or an error naming where it is. Nothing is silently `None`. No short row is padded, but
in an irregular grid that `Cut` reads, where a short row's missing cells are no value. No digit is rounded but a float
field's, which holds the float nearest its cell's number (no field is a `Decimal`).

## A reader

A reader is a [msgspec](https://jcristharif.com/msgspec/) row struct, whose fields say where each value comes from,
and the stages that read its file: a format, then a stage for each quirk the file has. Each stage is a frozen value,
configured by keyword; a stage with one required setting may take it first, unnamed (`Trailer(pattern)`,
`Zip(member)`):

```python
import datetime as dt
import re
from typing import Annotated

import msgspec

import flatread as fr
from flatread.errors import ReadError


class Rate(msgspec.Struct, frozen=True):
    day: Annotated[dt.date, fr.Label("Date"), fr.Format("%m/%d/%Y")]
    rate: Annotated[float | None, fr.Label("Rate")]


RATES = fr.Reader(Rate, fr.Csv(final_line_ending=True), null_values=["ND"])

assert RATES.rows(b"Date,Rate\n01/02/2026,4.33\n01/05/2026,ND\n") == [
    Rate(dt.date(2026, 1, 2), 4.33),
    Rate(dt.date(2026, 1, 5), None),
]
assert RATES.frame(b"Date,Rate\n01/02/2026,4.33\n").columns == ["day", "rate"]

for cut in (b"Date,Rate\n01/02/2026,4.33", b"Date,Rate\n1/2/2026,4.33\n", b"Date,Rate\n01/02/2026,4.33,x\n"):
    try:
        RATES.rows(cut)
    except ReadError as e:
        print(e)
# the body's end is not the file's, which always ends its last line with a line ending: it was cut
# the 'Date' cell '1/2/2026' is not a date written %m/%d/%Y: row 2
# row 2 has 3 fields, not the header's 2
```

A reader has two outputs: `reader.frame(body)`, a polars DataFrame of the struct's fields, and `reader.rows(body)`, a
list of the struct. Both take the body's bytes, so either passes straight to an HTTP client's body reader. Build a
reader once, at import, and share it: it holds no state between reads. A row number is the row as the file numbers it:
its line in a text file (the header is line 1), its row in a sheet.

**The markers** go in each field's `Annotated`. `flatread` exports them beside the stages, so one import builds a
reader: `Label` (the header's text, and other words a header writes it in), `Format` (a date or time's chrono
format, its zone, its alternatives; `%q` writes a quarter), `Flag` (a boolean's words), `AsWritten` (every cell its
text exactly as written, a sheet's number too), `Joined` (a date written across two columns), `Span` (a fixed-width
column's place), `Cell` (a sheet cell stating a field for every row), `Link` (an HTML cell's `href`), `NonFinite` (a
float that holds NaN and the infinities, in the file's own words where it names them), `NumberText` (a sheet's number
field whose cells may be stored as text), `Carried` (a group's label written on its first row alone, each empty cell
below taking it), `Numbered` (a field no cell holds: each row's number in the file, or its place in the table),
`Spilled` (an unquoted file's text field that may hold its separator) and `Annotation` (an SDMX series' field read
from its annotation of a type). A text field's pattern is msgspec's own `Meta(pattern=...)`, which every read searches
for as msgspec does, with Python's `re`; a `Meta` key no read checks (`tz`) raises `LayoutError`.
A field that admits `None` may be empty, and a field with a default takes it where its cell is empty; any other empty
cell raises. A `Literal` field holds one of its values, typed as they are.

**A quirk is a stage, and a stage wraps another.** A pipe file published under two headers, closed by a line
counting its rows, takes a table finder that reads the count, over one whose header rule knows both headers:

```python
class Volume(msgspec.Struct, frozen=True):
    symbol: Annotated[str, fr.Label("Symbol")]
    volume: Annotated[int, fr.Label("Volume")]
    shares: Annotated[int | None, fr.Label("Shares")]


# The whole header, and the older one without Shares.
TWO_HEADERS = fr.Headers(lacking=[(), ("shares",)])
VOLUMES = fr.Reader(
    Volume,
    fr.Csv(separator="|"),
    table=fr.Trailer(re.compile(r"Rows: (?P<count>\d+)"), table=fr.Header(header=TWO_HEADERS)),
)

assert VOLUMES.rows(b"Symbol|Volume\nAAA|10\nRows: 1\n") == [Volume("AAA", 10, None)]
assert VOLUMES.rows(b"Symbol|Volume|Shares\nAAA|10|4\nRows: 1\n") == [Volume("AAA", 10, 4)]

for cut in (b"Symbol|Volume\nAAA|10\n", b"Symbol|Volume\nAAA|10\nRows: 2\n"):
    try:
        VOLUMES.rows(cut)
    except ReadError as e:
        print(f"{type(e).__name__}: {e}")
# TruncatedFileError: the last line 'AAA|10' is not the file's trailer: the body was cut
# ControlTotalError: the trailer counts 2 rows, and the body holds 1
```

[`docs/examples/README.md`](docs/examples/README.md) shows every stage, option and marker on a short excerpt of a real
file that needs it.

## The stages

A reader is `Reader(Row, format, table=..., shape=..., cells=[...], source=...)`. Its source opens the body, its
format reads the body into a grid, its table finder finds the table in the grid, its shape reshapes the table, and its
cleaners clean each column's text. Then every cell is typed by its field, strictly: `null_values` are the file's words
for no value, and `empty` says whether a table of no rows is an answer.

| Job | Stages |
|---|---|
| source | `Zip` (a zip's member, each of its members in turn, a body zipped or bare, or a member of a zip in a zip), `Transcoded` (a legacy encoding) |
| format | `Csv`, `Fixed`, `Sheet` (xlsx and xls, BIFF3 and BIFF4 too), `Text`, `Xml`, `XmlRecords`, `Html`, `HtmlRecords`, `Pdf` (laid out by a `Layout`), `Sdmx`, `Derived` (a file another reader reads first) |
| table finder | `Header` (the default), `Headerless`, `Preamble`, `Titled`, `Noted`, `Cut`, `Found`, `Report`; and over one of them, `Trailer`, `Beside`, `Sectioned`, `Given` |
| header rule (a finder's `header=`) | `Headers` (a file published under several headers), `Named` (a header that names its columns in any order) |
| shape | `Long` (a wide table read long), `Keyed` (a report's run of values, a row per key), `Observations` (SDMX's statuses) |
| cleaner | `Padded`, `Thousands` |

Each stage's docstring says what it reads and what it refuses. A finder counts the file's rows as an error numbers them,
by the line each starts on: `Header(header_row=3)` is the row an error calls row 3, a CSV row whose quoted cell runs
over two lines counting two, and `Headerless(skip=2)` drops the rows numbered 1 and 2. A zip too large to hold is read
beside the reader, as its download arrives: `stream_zip(chunks, member)` yields the member's bytes as they inflate and
checks its CRC-32 at its end, for a reader of the member or of its blocks of whole lines.

A format imports its parsers when it reads, so a CSV-only install needs no extra and loads no HTML, PDF, XML or workbook
library: `Sheet` needs none for an `.xlsx` or an `.xls` and the `excel` extra for a BIFF3 or BIFF4 workbook (Excel 3 and
4), `Sdmx` none (the native core reads an SDMX-ML message), `Xml` and `XmlRecords` the `xml` extra, `Html` and
`HtmlRecords` the `html` extra, and `Pdf` the `pdf` extra. `Html` and `HtmlRecords` read through libxml2's HTML parser,
so a page reads as the libxml2 inside lxml parses it. lxml's Windows wheels bundle libxml2 2.11, which keeps the text of
a CDATA section in a cell and nests one level deeper before its 256-level limit. Elsewhere lxml bundles 2.14.

## Errors

Every error a read raises is one of two kinds, both `ValueError`s:

- `flatread.errors.ReadError`: the body is not the file its reader describes. Its message names where: the row, the
  cell, the line or the member, which the error also holds as `row`, `label` and `member`. Its subclasses are the
  kinds worth telling apart:

  | class | the body |
  |---|---|
  | `EmptyBodyError` | holds nothing to read |
  | `RaggedRowError` | has a row wider or narrower than its header, or a fixed-width line of another width |
  | `TruncatedFileError` | was cut: it ends inside a zip member or an XML element, before a title or trailer, or not as the file ends |
  | `ControlTotalError` | states a count, in a trailer or a title, that is not the rows it holds |
  | `UnknownLayoutError` | is laid out as another file: a header, root, sheet, title or zip member not the reader's |
  | `CorruptArchiveError` | is a zip that will not open, or holds a member that will not inflate or fails its CRC-32 |
  | `EncodingError` | is not the text encoding it is written in (an XML body's too), or declares a charset no codec reads |

  A cell that is not its type, or a body past a bound (below), is a plain `ReadError`.
- `flatread.errors.LayoutError`: the reader is declared wrong (a text file's time field with no `Format`, spans that
  overlap, a marker on a field it cannot mark, a setting a stage does not take, a pattern of bytes, stages
  that cannot read together). It is raised when the reader is built; only a few show at the first read (a records
  stage of one's own naming a field the struct lacks). A stage's misspelled setting is a `TypeError` at its call.

Catch `ReadError` to handle bad data, and let a `LayoutError` fail loudly. No other exception escapes a read: a
parser's own error, or its panic (polars' and calamine's are `BaseException`s), is a `ReadError`.

**Hostile bodies.** A read is bounded by its body: a zip member inflates to at most 1 GiB in all, a PDF's streams
decode to at most 128 MiB and its forms nest 16 deep, an SDMX message holds at most 1 MiB outside its series, an
`.xlsx` or `.xls` sheet spans at most 2^23 cells and 16,384 columns, none past Excel's last cell, `XFD1048576`, a
workbook's sheets 2^23 cells in all, and a CSV is at most 4 GiB. A CSV's grid, its rows padded to the widest, and a
sheet's span each hold at most 4 cells a byte of the body (2^20 under 256 KiB), each column counted as what a read
spends on it: 512 cells (8 KiB) a CSV's, 1,408 under `Cut` and 1,280 under `Noted`, and 704 a sheet's. A workbook's
sheets hold at most 256 bytes of text a byte of it (16 MiB under 64 KiB), a shared string counted for each cell naming it
and each cell's text twice, in its column and its row's raw text; an `.xls`'s shared strings and shared formulas are
held to it before calamine opens the workbook, as calamine copies them into each cell. Past a bound
the read raises `ReadError`, before it holds the rest. A sheet's grid holds some 70 bytes a cell as it is read (each cell's text, kind, number and moment,
and each row's text and number): one at the 2^23-cell bound some 550 MiB.

**Exact cells.** flatread's native core, in Rust, splits a CSV as Python's `csv` module reads its lines and types its
plain columns, each a thread a core. A number padded with whitespace (`" 5"`) is refused unless a `Padded` cleaner strips
it, and a float that underflows (`1e-400`) is refused, where polars' own parser reads `5` and `0.0`. A sheet's cell is
read by the kind its workbook stored: a number written as text (`"2"`) is no number unless the field is `NumberText()`,
and a number cell is no text unless the field is `AsWritten()`. An `.xlsb` or `.ods` is not read.

Each release's changes, and how to move a reader from the one before, are in [`CHANGELOG.md`](CHANGELOG.md).

## Stages of one's own

A stage the built-in ones lack is a class implementing one protocol of `flatread.extend`: `Source` (opens the body as
a stream), `Parser` (a format: reads it into a grid of `Lines` or `Cells`), `TableFinder` (finds its `Table`),
`HeaderRule` (names its columns), `Shaper` (reshapes it), `Cleaner` (cleans a column's text) or `Records` (a PDF's
records out of its lines, each a `PdfLine`). Each but a cleaner is handed the read's `ReadContext`, where it notes what
the stages after it need; a header rule, a shaper and a cleaner are handed the struct's fields as `Column` values.
Each protocol's docstring names the members beside its methods that the reader reads off a stage of it (a finder's
`header` rule, a format's `exact`), and every kind of stage may define `check(columns, stages)`, which the reader calls
when it is built, handed its stages (`Stages`), to refuse a struct or stages it could never read. A stage built on
another reader reads it through `frame_and_context(reader, body)`, the frame beside the read's context, and an `Html`
subclass lays a table out by `table_header`, `table_cells` and `cell_text`, which load the HTML parser on their first
use. A cleaner is the smallest:

```python
import polars as pl

from flatread import extend as fx


class Starred:
    """A figure a star marks as revised (``1,234*``), read without its star."""

    def clean(self, cells: pl.Series, column: fx.Column) -> pl.Series:
        return cells.str.strip_chars_end("*") if column.scalar in {int, float} else cells


class Revision(msgspec.Struct, frozen=True):
    series: Annotated[str, fr.Label("Series")]
    value: Annotated[float, fr.Label("Value")]


REVISIONS = fr.Reader(Revision, fr.Csv(), cells=[Starred(), fr.Thousands()])

assert REVISIONS.rows(b'Series,Value\nSales,"1,234*"\nStocks,5\n') == [
    Revision("Sales", 1234.0),
    Revision("Stocks", 5.0),
]
```

## Install

```
uv add "flatread[excel,xml,html,pdf] @ git+https://github.com/kelsayed17/flatread@v1.0.0"
```

Python 3.14; polars and msgspec, plus each extra's parsers: `excel` xlrd, `xml` lxml, `html` lxml and Scrapling, `pdf`
pdfminer.six. flatread's native core is Rust, built on install, and reads an `.xlsx` and an `.xls` itself, through
calamine, with no extra; xlrd, the `excel` extra, reads a BIFF3 or BIFF4 workbook alone. A stage whose extra is not
installed raises `LayoutError` naming it as the stage is built (`Html reads HTML through scrapling and lxml: install
flatread[html]`), and a BIFF3 or BIFF4 workbook, which only its body reveals, `ReadError` as it is read. A git install
needs a Rust toolchain (1.88 or later; `rustup` installs one). Each tag's GitHub release carries a wheel for Linux
(glibc and musl, x86_64 and aarch64), macOS (arm64 and x86_64) and Windows (x86_64), which installs with no toolchain.

## Versions

1.0.0 replaces 7.x's class-per-quirk readers, each quirk a class composed by inheritance, with this API: a reader
built from stage values. Its `CHANGELOG.md` entry maps each 7.x reader and switch to its stage, option or marker. Pin
a tag, as above, not a range.

- **A patch release** (1.0.1) changes no name and reads no body to other rows than it did. It may refuse a body the
  release before read wrong, a defect it fixes, and its `CHANGELOG.md` entry says which.
- **A minor release** (1.1.0) adds to the API: a stage, an option, a marker. A reader declared for the release before
  builds as it did and reads each body it read to the same rows; it may read a body the release before refused.
- **A major release** (2.0.0) is any that changes what a reader declared for the release before must read, or how it
  is declared. Its `CHANGELOG.md` entry names each change and what such a reader must change.

A tag never moves once pushed, and every release has a tag and a `CHANGELOG.md` entry.
