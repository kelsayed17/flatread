# A native core and the 1.0 API

Status, 2026-11-29: steps 1 to 5 are done (1.0: 7.x deleted, `flatread.next` is `flatread`; step 5's date kernel,
sheet reader and SDMX grid). The sections below are the design as it was planned, but for the sheet reader, which the
non-goals did not foresee.

## Intent

flatread 1.0 has one public API and two outputs. `reader.frame(body)` returns a polars DataFrame of the row struct's
fields, and `reader.rows(body)` returns a list of the struct. A reader is built from values, as `flatread.next` builds
one. Internally, its hot paths are Rust, held cell for cell to the Python they replace.

## What exists today (0.5.0, `47f9ccf`)

- Two APIs side by side. The 7.x readers are a class per quirk (`flatread.delimited`, `flatread.sheets`, ...). The
  `flatread.next` preview builds a reader from values: `Reader(Row, Csv(...), table=Trailer(...))`. The README already
  says 1.0 is when `next` replaces 7.x.
- No Rust of its own. polars, msgspec and calamine are native, and flatread drives them from Python.
- Measured on an M4 Max, best of 7, with the bodies from `benchmarks/test_speed.py`:

  | read | time | where it goes |
  |---|---:|---|
  | `next` CSV, 3.1 MB, `frame` | 13.7 ms | polars' own `read_csv` is 5.5 ms; the rest is 20 to 40 separate `collect`s of checks |
  | `next` CSV, `rows` | 25 ms | plus about 11 ms of Python building 100k structs |
  | `next` CSV, `misquoted=True` or the grid fallback | 137 to 265 ms | pure-Python `csv.reader`, plus building rows |
  | `next` SDMX, 1.5 MB | 38 ms | a Python loop over the observations |
  | PDF | 25 ms | pdfminer, pure Python: out of scope |

- The CSV format reads a body four ways (`_parsed`, `_spanning`, `_split`, `_whole`), plus a typed fast path
  (`typed`, with a regex row check run in a thread). Each way is a heuristic that makes polars agree with
  `csv.reader`, and each falls back to the next: about 350 lines.

## Goals

1. **The public API, smallest and complete.** `import flatread as fr` gives the reader and every stage. A reader has
   two public methods, `frame` and `rows`. Field markers live in `flatread.fields`, errors in `flatread.errors`, and
   the protocols for writing a stage of your own in one module of their own. Internals such as the engine, the read
   context and the grids are not part of the reader-author's surface.
2. **Rust where the time is.** One tokenizer for delimited text with `csv.reader`'s exact semantics replaces all four
   CSV readings and the typed fast path. One pass types plain text columns, and one reads dates and times.
3. **Nothing read differently.** Each kernel is held to an oracle in the test suite: Python's `csv` module for the
   tokenizer, and the polars expressions it replaces for the typer. Hypothesis tests compare the two on generated
   bodies.

## Non-goals

- A third output (an iterator, a lazy frame, an Arrow table). The two outputs are the API.
- Rewriting what is already native and is the cost itself: zlib's inflate. (polars' date parsing was native too,
  but reading a date exactly took three more passes and a join: step 5 moved it. calamine's sheet load was too, through
  fastexcel, until a sheet's grid needed three or four of its loads, each a whole parse of the sheet, to tell each
  cell's kind and its every digit: no one fastexcel load gives both. On a 50,000-row sheet the grid took 82 ms, 151 ms
  with a date column, against 39 ms and 51 ms for one load; read in the native core through calamine's own streaming
  cell reader, each cell's kind and value at once, it takes 44 ms and 56 ms. Step 5 moved it too. calamine is held
  at 0.36.1, fastexcel 0.21's own, by `Cargo.lock`: 0.38.0's streaming parse alone of those sheets took 40.8 ms and
  51.1 ms, where 0.36.1's takes 35.3 ms and 45.8 ms, best of 7, so a bump is timed so before it lands.)
- PDF in Rust. pdfminer is the cost, and a PDF parser is its own project.

## Approaches

- **A. A Rust extension inside flatread (chosen).** A PyO3 module `flatread._native`, built by maturin, in the same
  style as fnquant-kernels: edition 2024, `unsafe_code` denied (three calls allowed where they stand, each with its
  proof), release profile. Columns cross into polars as Arrow arrays through the Arrow PyCapsule interface
  (`rust/stream.rs`, on arrow-rs's C stream), so flatread depends on no polars crate and no polars version.
- **B. pyo3-polars, typing inside a polars plugin.** It would put the kernels in polars expressions, but it ties
  every wheel to polars' Rust ABI and version, and builds the polars crate (minutes per build).
- **C. Keep Python and merge the collects.** This is cheapest and gains perhaps 1.5x on the fast path. It does
  nothing for the grid paths, which are where the 10x is.

## The design

### Native core (`rust/lib.rs` → `flatread._native`)

- `split_csv(body, separator, quote, strict)` returns one Arrow record batch: the cell columns `0..w` (Utf8View, an
  empty cell null, a short row padded with nulls), and `width`, `raw` and `number` per row. A row is what
  `csv.reader` reads from the body's lines split at LF: CRLF ends a line, and a lone CR is cell text. A quoted cell
  may span lines, and a doubled quote is one quote. In strict mode, a character after a closing quote other than the
  separator or a line end raises; in loose mode (`misquoted`), it is text, and a quoted cell open at the end runs to
  the end. The errors carry `csv`'s own wording, so messages do not change.
- `type_plain(frame, fields, null_values, exact)`: one pass over each text column for an `int`, `float`, `bool` or
  `str` field, with null words, exact mode and underflow, each column cut in pieces of 16,384 rows, a thread a core
  past 50,000 cells. A column holding a cell its field refuses comes back refused, and the engine types it again in
  polars to name the cell.
- `split_fixed(frame, spans)`: a fixed-width file's lines cut at their spans, as `Fixed`'s grid cut them in polars. A
  line laid out (as long as the last span's end, only spaces between its spans) holds each span's characters
  stripped of spaces; any other line holds none.
- `read_moments(frame, formats, kind, end, nulls)`: a date, time-of-day or time column read by its field's formats,
  each cell as `_moment` read it in polars: chrono took each number greedily and `strftime` refused a cell it writes
  otherwise; a period is matched by its pattern. Blank cells and the file's words for no value are blanked in the
  same pass, and a run of one cell (a long table's date) is read once. A zone, any other directive, or a leap second
  is polars' to read.
- `Workbook(body)`, an `.xlsx` or an `.xls` (BIFF5, BIFF8) open in calamine, and its `read(name, nulls, cells,
  columns)`: one parse of a sheet into its grid's text, kinds, floats and moments, each an Arrow batch of its columns,
  from row 1 and the first column holding a cell. An `.xlsx` sheet is streamed cell by cell (`worksheet_cells_reader`),
  so a span it declares allocates nothing and one its cells make past *cells* cells or *columns* columns (Python's
  caps, 2^23 and 16,384) is refused as it is found; an `.xls` is bounded before calamine builds it, by the records
  calamine reads: each sheet's cells from its BOUNDSHEET's place, its DIMENSIONS, and its sheets' spans in all
  (`check_xls(body, cells, columns)`, `rust/xls.rs`, held to the Python it ports, `tests/support/xls_bound.py`: 5 ms for
  a million-cell sheet, where Python's took 220, against calamine's own 20 ms open and 29 ms read).
  A number cell's text is its shortest round-trip (ryu); a date cell's moment is calamine's, its milliseconds rounded,
  and Excel's day 60, a date of no year from 1 to 9999 and an error cell no word for none names are refused
  (`SheetError`), naming the cell.
- `Workbook(body, strings, inflated)` checks each part calamine reads of an `.xlsx`, as it opens it and as it reads a
  sheet, before calamine reads it, found as calamine finds it by calamine's own zip and XML readers (`rust/xlsx.rs`):
  the bytes it inflates to, past *inflated* (`flatread._zip._INFLATED_MAX`, 1 GiB), whatever size the zip declares,
  since zip 8.6 inflates a deflated part to its end; and the shared strings their part counts (`uniqueCount`, which
  calamine reserves room for, unchecked) and holds (counted as it inflates), past *strings* (2^23). A part that could
  not reach them at deflate's 1032 to 1 is not inflated twice.
- A panic is caught at the boundary and raised as `ReadError`, as polars' already are.

### Public API (1.0)

- `flatread` exports `Reader` and the stages; `flatread.next` becomes the top level, and 7.x's modules go once
  `next` reads everything they read (fixed width `Span`, `Joined`, `Cell`, XML).
- `Reader.read` (the frame plus its `ReadContext`) is no longer public: a stage reads the context through the
  protocol it implements.
- `Lines`, `Cells`, `Table`, `Grid`, `Kind`, `Stream`, `ReadContext`, `HtmlRows` and the protocols move to
  `flatread.next.extend` (`flatread.extend` at 1.0), the module for writing a stage; `Engine` is private.
- `AsWritten` moves to `flatread.fields`, beside the other markers, and replaces `Reader(as_written=...)`: one way to
  say a field's cells are their text as written.
- A table finder's `stated` and `vouches` are the finder's own constants, not constructor arguments.

## Constraints

- Python 3.14 only. One abi3 wheel per platform is not available below 3.14's stable ABI, so it builds per platform.
- A git install now needs a Rust toolchain. Consumers pin tags, so none breaks before upgrading. Shipping wheels
  (a release workflow, as fnquant-kernels has) is a separate step, and publishing needs the owner's go-ahead.
- CI's runners have Rust installed. Every job that installs flatread builds the extension.

## Order of work

1. Packaging (maturin), `split_csv`, and the CSV format rebuilt on it; the four readings deleted. (Done.)
2. `type_plain`, its columns over a thread a core, and the CSV typed path deleted. (Done.) `build_rows` was measured
   and dropped: `rows()` is Python object creation (polars' `to_list` and msgspec's constructor, about 5 ms each per
   100k rows), which Rust would have to do as well.
3. The API moves above. (Done.)
4. Porting the 7.x readers `next` lacked (`Span`, `Joined`, `Cell`, XML), then deleting 7.x and moving
   `flatread.next` to the top level: 1.0. This is its own project. The ports are done on the
   `claude/flatread-1.0-ports` branch (`Fixed`, `Joined`, `Cell`, `Xml` and `XmlRecords`). Deleting 7.x and the
   move to the top level followed once its tests stated their outcomes and held 7.x's guarantees. (Done.)
5. Later native kernels, each its own change: date parsing (`strptime` held exactly, about a third of a long table's
   read; done, `read_moments`), the sheet reader (the grid's three or four fastexcel loads of a sheet, each a whole
   parse, become one, with calamine in the core; done, `Workbook`) and the SDMX grid (a Python loop over lxml's
   events, some 28 ms of the benchmark's 32: the one path where `next` only matches 7.x; done, `read_sdmx`). The
   message streams through quick-xml held to what libxml2 refuses (`rust/xml.rs`), each check of its layout made where
   lxml's `iterparse` made it (`rust/sdmx.rs`), and a hypothesis test holds it to that reading, kept as
   `tests/support/iterparse.py`. Best of 7 on an M4 Max, the benchmark's 1.5 MB message reads in 8.0 ms where it took
   32.5, a 65 MB message of a million observations in 285 ms where it took 1,198, and 50,000 series by series in 106 ms
   where they took 728. `Sdmx` needs no extra installed. A message declaring a DTD or an encoding other than UTF-8 is
   refused, where lxml read it. The core links two quick-xml releases: 0.41, calamine 0.36.1's (held, above), with its
   encoding feature, which `rust/xlsx.rs` also reads an `.xlsx`'s parts with, as calamine does, under the key
   `calamine-xml`; and 0.42, the SDMX kernel's, which reads UTF-8 as `str`.

## What `next` still lacks before 7.x goes

An audit of every 7.x reader class, switch and hook against `next`'s stages (2026-11-27) found more than the four
ports above. Each has since had a `next` stage or option, or been consciously dropped (both listed below). The last
was **the helpers**: `parse_html`, `cell_text`, `text_layer`, the zip helpers (`StreamedZip`'s forward reader among
them), `Column` and `PdfLine` lived in 7.x's modules, and `next` imported them from there. They moved to private
modules both build on (`flatread._columns`, `_zip`, `_html`, `_xml`, `_sdmx`, `_pdf` and `_excel`), and an import
contract holds `next` to them; `Column` and `PdfLine` are part of `next`'s protocols, so `flatread.next.extend`
exports them.

Done since the audit, on `claude/flatread-next-markers`: a float field of NaN and the infinities (the `NonFinite`
marker, for `_non_finite`), a zip's member count (`Zip(members=)`, for `ZippedFile._members`), a forward-filled field
(the `Carried` marker; under a `Long` it refuses a table that drops cells or runs key by key, whose long rows are out
of the wide table's order), a row numbered by the file (`Numbered(of="file")`, for `_numbered`; a shape there, a
marker since), and a table in parts
(`Zip(every=True)`, for `ZippedFiles`: every member read in name order, a name's groups stating fields). On
`claude/flatread-next-sheets`: a workbook in parts (`Sheet(sheet=re.compile(...), every=True)`, for `EverySheet`: every
sheet read in workbook order through the reader's parts, as a zip's members are), the first of several sheets and one
found by a pattern (`Sheet(sheet=0)`, `Sheet(sheet=re.compile(...))`, for `FoundSheet` and `OneSheet`), BIFF3 and
BIFF4 workbooks (`Sheet` reads one through xlrd, known by its opening record, for `BiffSheet`), a sheet's blank rows
dropped or kept (`Sheet(blank_rows=)`, for `_blank_rows`; `Cut` drops them too, but places its header otherwise), a
header's cells stripped (`Header(strip=True)`, for `_strip`), a headerless table below rows it does not read
(`Headerless(skip=n)`, for `header_row` with no `_header`), and a number field a sheet may store as text (the
`NumberText` marker, for `_number_text` as a set). On `claude/flatread-next-api-polish`: `Numbered` made a marker,
so a long table numbered by the file reads as 7.x's `LongFile` with `_numbered` does (`row: Annotated[int,
Numbered(of="file")]` beside `shape=Long(keys=...)`). On `claude/flatread-next-csv-variants`: one table of a file of
several (the `Sectioned(pattern, at=, count=)` finder, for `SectionedCsv`: table *at* of *count*, each opening where a
row's raw text fullmatches the pattern, its rows numbered by the file), and a text field that takes a wide row's surplus
cells (the `Spilled` marker, for `SpilledCsv`: joined back by the finder that cuts the table below its header line).
On `claude/flatread-next-sdmx`: SDMX-CSV's strict `OBS_VALUE` check (`NonFinite(nan="NaN", inf="INF",
minus_inf="-INF")`, for `SdmxCsv._check`: each of the file's words read as its value, any other text read as NaN or an
infinity refused, natively and in polars; `+INF`, which 7.x took, is refused), and a data set's series
(`Sdmx(rows="series")`, for `SdmxSeries`: a row a series, its attributes and, by the `Annotation` marker, for
`_described`, its annotations' texts, in the struct's order).

On `claude/flatread-next-stream-zip`: one member of a zip too large to hold, read as its download arrives
(`stream_zip(chunks, member=, alone=, nested=)`, for `StreamedZip`). It is a function beside the reader, not a source:
a reader would have to take an async, forward-only stream, and its finders need the whole table (a trailer is at its
end), so the function yields the member's bytes for a reader of the member, or of its blocks of whole lines.

Dropped by design: a field carried before its table is read long (a `Carried` field under a `Long` that drops cells
or runs key by key, where 7.x filled the wide table first), which no known reader combines and `next`
refuses when the reader is built; a reader-wide label rule and format (the `_label` and `_format` hooks), a body check
(`CsvFile._check`), a check per part of a zip (`ZippedFiles._part`), and a sheet cell's value hook (`SheetFile._value`).
The struct is the schema: a field states its own label, and a type alias states a format once for every field that
uses it (`UsDate = Annotated[dt.date, Format("%m/%d/%Y")]`). A check of what was read belongs after `frame()` or
`rows()` (a part's rows carry the fields its name states), or in a table finder of one's own. A cleaner of one's own,
with `NumberText`, reads what `_value` did (a close written with its change, an erratum blanked, a text column's
stamps, dates written as text beside starred figures; `tests/test_reader.py` holds each), but for a date cell
in a text field (EIA's, `2025-01-15`): a text field takes one only `AsWritten()`, as its text (`2025-01-15 00:00:00`),
which no cleaner rewrites, so a `Derived` reader rewrites the frame of one that reads it so, and keeps `rows()`.
