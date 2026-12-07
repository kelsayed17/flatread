# Changelog

Each release's changes, newest first, and what a reader declared for the release before must change. Releases before
6.0.0 have no entry here; their tags and commit messages describe them. What a patch and a minor release may change is
in the README, under "Versions".

## Unreleased

**1.0: a reader is built from stages.** `flatread.next` is `flatread` itself, and 7.x's class-per-quirk readers are
gone with their modules (`flatread.archives`, `core`, `delimited`, `fixed`, `found`, `grids`, `layout`, `markup`,
`pages`, `pdf`, `reports`, `sdmx`, `sheets`). What a reader declared for 0.5.0 must change:

- **On `flatread.next`:** import `flatread` where it imported `flatread.next` (`import flatread as fr`), and
  `flatread.extend` for `flatread.next.extend`, and spell each setting as *One way to say each thing*, below, does.
- **On a 7.x reader:** build its `Reader` from the stage, option or marker each 7.x reader and switch became, in the
  table below. Each section of `docs/examples/README.md` shows one on a file that needs it. The paragraphs after the
  table say where a read differs from 7.x's; they name the API by its 0.5.0 name, `flatread.next`.

| 7.x | 1.0 |
|---|---|
| `CsvFile`, its `_quote_char`, `_closing_separator` | `Csv()`, `Csv(quote=None)`, `Csv(closing="always")` |
| `CsvText`, its `_misquoted` | `Csv()` under `Cut()`, `Csv(misquoted=True)` |
| a `_header = False` reader | `Headerless()`, and `Headerless(skip=n)` below rows it does not read |
| `HeadersCsv`, `NamedCsv` | `Header(header=Headers(...))`, `Header(header=Named(...))` |
| `File._blank_columns`, `File._unread` | `Headers(blank=...)`, `Headers(unread=...)` |
| `core.File` | `Reader(row, format, ...)`, built from stages, where each reader subclassed `File`: what a format of its own read in `_read` is a stage of one's own, of a protocol in `flatread.extend` (a `Parser` reads a body into a grid) |
| `core.Column` | `Column` (in `flatread.extend`), what a header rule, a shaper and a cleaner are handed, its `shape` gone with the `Shape` marker |
| `PreambleCsv`, `PreambleSheet` | `Preamble()` |
| `TitledCsv`, `TitledSheet` | `Titled([...])` |
| `TrailerCsv` | `Trailer(pattern)`, over the finder of the table above its trailer (`table=Header()` by default) |
| `SectionedCsv` | `Sectioned(pattern, at=, count=)` |
| `SpilledCsv` | the `Spilled` marker |
| `Thousands`, `ThousandsCsv`; `PaddedCsv`, `PaddedSheet` | `cells=[Thousands()]`; `cells=[Padded()]` |
| `FoundTable` (`FoundCsv`), its `_open`, `_numbered_rows`, `_section_prefix` | `Found(key=...)`, `open=True`, `numbered_rows=True`, `section=` |
| `SheetFile`, its `_blank_rows`, `_strip`, `_above` | `Sheet()`, `Sheet(blank_rows=...)`, `Header(strip=True)`, `Cut(above=n)` |
| `OneSheet`, `FoundSheet`, `EverySheet` | `Sheet(sheet=None)`, `Sheet(sheet=0)` with `table=Found(key=...)` (`AsWritten` for a cell as its text), `Sheet(sheet=re.compile(...), every=True)` |
| `BiffSheet`, `TextNumbersSheet` | `Sheet()` under `Cut()` (BIFF3 and BIFF4 through xlrd), `NumberText` on each number field |
| `SheetText`, `GroupedSheet` | `Sheet()` under `Cut()` (`AsWritten` for a cell as its text), `Cut(header_row=n, above=1)` with `shape=Long(keys=..., key_count=2, spacers=True)` |
| `TypedHeaderSheet` | `Sheet()`, which reads every header cell as its text (a date cell as `2026-10-29 00:00:00`) |
| `sheet_grid` | gone: `Sheet()` under `Cut()` reads the grid it returned, and a finder of one's own is handed it (`Cells`, in `flatread.extend`) |
| `NotedSheet`, `DatedSheet`, `BesideSheet` | `Noted()`, `Noted(ends="undated")`, `Beside(at=...)` |
| `GridFile`, `BlankEnded`, `TitledGrid`, `BesideGrid`, `FilledHeader` | `Cut()` under the format (a `Parser` of one's own for a grid of its own), `Cut(ends="blank")`, `Cut(title=...)`, `Cut(band=...)`, `Cut(filled=...)` |
| `LongFile`, its switches, `File._repeats` | `shape=Long(keys=...)`, each switch an option but `_header_needs_rows`, the reader's `empty`, `Long(repeats=True)` |
| `FixedWidthFile` | `Fixed()` and `Span` fields; a file laid out for print, `Text()` under `Report(...)` |
| `TextFile`, `ReportFile`, its `_blank_lines`, `KeyedReport` | `Text()`, `Text(blank_rows="drop")` under `Report(...)`, `Text(blank_rows="keep")` for `"read"`, `shape=Keyed(...)` |
| `HtmlFile`, its `_table_selector`; `HtmlRecords` | `Html()`, `Html(selector=...)`; `HtmlRecords(record=...)` |
| `pages.cell_text`, `pages.table_header`, `pages.table_cells` | `flatread.extend`'s `cell_text`, `table_header` and `table_cells`, the helpers an `Html` subclass lays a table out by |
| `pages.anchor`, `pages.href` | the `Link` marker: a field read as the `href` of its cell's one link |
| `pages.Element` | `Element` (in `flatread.extend`), scrapling's `Selector`, which an `Html` or `HtmlRecords` subclass's methods take |
| `pages.parse_html`, `pages.table_frame` | gone: `Html` and `HtmlRecords` parse the page, hand `tables()` and `records()` its `Element`, and read each cell by its field |
| `pages.Grid` | `HtmlRows` (in `flatread.extend`), what an `Html` subclass's `rows()` returns, as `HtmlFile._grid` returned a `Grid`: its `stated` by field, where `Grid`'s was by label |
| `pages.cells`, `pages.rows` | gone: an `Element` is scrapling's `Selector`, so `row.css("td, th")` finds a row's cells and `table.css("tr")` a table's rows, as they did; `table_cells` reads the rows below a header, refusing a table that holds another, as `rows` refused it |
| `pages.text` | gone: `cell_text` reads a cell's text as its page renders it, its runs as written, each run of whitespace one space, where `text` kept the whitespace as written: an element's text so is its `get_all_text(separator="", strip=False, ignore_tags=(), valid_values=False)`, stripped, as `text` read it |
| `XmlFile`, `NestedXml` | `Xml(root=, record=)`, `XmlRecords(root=, record=)` |
| `markup.parse_xml` | gone: `Xml` and `XmlRecords` parse the document as it did (entities left unexpanded, no network, a cut body refused), and an `XmlRecords`' namespaces callable is handed its root (`Root`, in `flatread.extend`); a document that is no table is lxml's to parse, by the parser it built (`etree.XMLParser(resolve_entities=False, no_network=True, recover=False)`) |
| `PdfFile`, `LaidOutPdf` | `Pdf(records)`, `Pdf(records, layout=Layout(...))` |
| `pdf.text_layer` | gone: `Pdf(records)` hands its `Records` stage the text layer's lines (`PdfLine`, in `flatread.extend`) |
| `pdf.PdfLine` | `PdfLine` (in `flatread.extend`), one line of a page's text layer, which a `Records` stage reads |
| `SdmxObservations`, `SdmxSeries`, `SdmxCsv` | `Sdmx(...)` with `shape=Observations(...)`, `Sdmx(rows="series")`, `Csv()` and `NonFinite(nan=, inf=, minus_inf=)` |
| `SdmxData`, its `_prefixes`, `_data_set_id`, `_zipped_member` | `Sdmx(data_set=, root=, data_set_element=, series=, observation=, annotations=)`, `Sdmx(namespaces=...)`, `Sdmx(id_attribute=...)`, `source=Zip(member)` |
| `SdmxStructure` | `XmlRecords(...)` with SDMX-ML's namespaces |
| `ZippedFile`, its `_members`; `ZippedFiles`; `ZippedOrBare` | `source=Zip(member)`, `Zip(members=n)`; `Zip(member, every=True)`; `Zip(member, bare=True)` |
| `zip_names`, `zipped_member` | gone: `zipfile` lists a zip's members, `source=Zip(name)` reads the one a `str` names, and `stream_zip(chunks, member)` yields a member's bytes, for one that is no table |
| `StreamedZip`, `Transcoded` | `stream_zip(chunks, member)`, `source=Transcoded(encodings)` |
| `Carried`, `File._numbered`, `Reshaped` | the `Carried` marker, `Numbered(of="file")`, `Derived(inner=, transform=)` |
| the `Shape` marker | msgspec's `Meta(pattern=...)`, which searches where `Shape` fullmatched |
| the `_label` and `_format` hooks, `CsvFile._check`, `ZippedFiles._part`, `SheetFile._value` | dropped: a field states its label and a type alias its format; a check reads `frame()` or `rows()`; a `Cleaner` of one's own reads what `_value` did |

`import flatread` loads the markers alone, and each stage on its first use, so a module that only declares row structs
imports no polars, as `flatread.fields` promised. Every public signature resolves (`help()`, an editor's hover): a
type a signature names from an extra (an HTML `Element`, an XML root) is an alias that loads no parser.
`flatread.extend` exports `Element`, which an `Html` or `HtmlRecords` subclass's methods take. Building an `Xml` or
`XmlRecords` stage loads lxml, the `xml` extra, as it did (an `XmlRecords`' reader compiles its paths by it, refusing
one that is no XPath when it is built), as the package's docstring now says, where it said every format loads its
parser only when a body of it is read, as every other format does.

**A reader declared wrong is refused when it is built.** One declared in one of these ways raises `LayoutError`,
naming what is wrong, where it read the file wrong, raised at the first read, or let an `AttributeError` or a
`TypeError` escape:

- A text where a setting takes a collection (`null_values="ND"`, `Headers(unread="Filler")`, `Named(blank=...)`,
  `Long(beside="day")`, `Observations(statuses="AB")`, a `Label`'s or a `Format`'s `alternatives`), which was read as
  its characters: `null_values="ND"` read a cell `N` as no value. A collection's items are held to their kind too
  (`null_values=["ND", 5]`), and a sequence takes no set, which keeps no order (`Transcoded({"cp1252", "utf-8"})`).
- A pattern that is no compiled one of `str`, alone, in a union or in a sequence (`Trailer(r"...")`,
  `Titled([r"..."])`, `Long(keys=r"...")`, `HtmlRecords(heading_pattern=r"...")`, `Keyed(cell=r"...")`,
  `Sheet(sheet=re.compile(b"..."))`).
- A setting of a `Label`, `Format`, `Flag`, `Joined`, `Span`, `Cell` or `Annotation` that its annotation does not
  admit (`Label(1)`, `Format(5)`, `Flag(true=True, false=False)`, `Span("0", 3)`), as a stage's is, and the reader's own `empty`
  (`empty="yes"`).
- A marker of one kind given a field twice (`Annotated[str, Label("A"), Label("B")]`, two `Format`s, two `Flag`s, two
  `AsWritten()`s), of which the first alone was read and the rest dropped: a second `Label` is no other word for the
  label, as its `alternatives` are, nor a second `Format` another format. A second `Numbered` was refused so already.
- A struct of no field a table's cells hold, each `Numbered`, a `Cell`'s or one a stage states (a given value, a
  trailer's group, a part's name's), whose every read was refused: `Preamble` let an `IndexError` escape, and `Header`
  and `Headerless` refused every file's header or rows as not the struct's empty one.
- A `Transcoded` source under a format that decodes its own bytes, in the encoding its file declares (`Xml`,
  `XmlRecords`, `Sdmx`, `Html`, `HtmlRecords`, `Sheet`, `Pdf`, or a `Derived` whose inner reader reads one), which
  read the UTF-8 it was handed as mojibake (`CafÃ©`), or a sheet as a corrupt archive.
- A msgspec `Meta` key no read checks (`Meta(tz=True)`), which was dropped: a read checks `ge`, `gt`, `le`, `lt`,
  `multiple_of`, `min_length`, `max_length` and `pattern`, a pattern searched as msgspec searches it. A
  key that documents a field (`title`, `description`, `examples`, `extra_json_schema`, `extra`) is taken.
- A stage its struct or its format cannot read, which was refused at the first read: `Long(beside=...)` naming no
  record field, `Long(key_count=2)` whose key fields no group names, `Keyed(key=...)` naming no field or the
  last, `Found(key=...)` or `Found(section_field=...)` naming no field, `Headerless(fields=...)` naming one, a `Report`
  group naming no field, and `Noted(ends="undated")` or `Beside()` under a format other than `Sheet`. A table finder
  of one's own checks so by defining `check(columns, stages)`, which `Given`, `Beside` and `Sectioned` hand to
  their own finder.
- A `Given` value for a field its own finder states too (a trailer's group), which the finder's replaced; and under
  `Fixed`, a `Headerless(fields=...)` a `Given`, `Sectioned` or `Trailer` hands the grid to, of fields other than the
  spanned ones in order, as one the reader takes directly is.
- A `Given` value its field refuses (`Given({"code": "3.7"})` for a field of whole numbers), which every read
  refused: a reader types each given value when it is built, as a read types it, and holds it to the rules a row's
  value is held to (a word for no value where every row holds one, its `Literal`, a `Meta` bound, NaN), the error
  naming the value and what refuses it (`the 'code' value '3.7' of the given values is not a whole number`).
- A declaration that never reads: `HtmlRecords(heading=...)` without `heading_pattern`, or the reverse (its
  `heading_pattern` defaults to `None`), a `Link()` field under a format other than `Html` or `HtmlRecords`, and
  `Csv(quote=None, misquoted=True)`. `AsWritten()` on a field that is no text still reads: each of its cells is typed
  as written, no word for no value or cleaner applied.
- A stage whose extra is not installed: building an `Xml`, `XmlRecords`, `Html`, `HtmlRecords` or `Pdf` stage raises
  `LayoutError` naming the extra to install (`Html reads HTML through scrapling and lxml: install flatread[html]`), its
  parser found but not loaded, where the import's `ModuleNotFoundError` escaped naming the module alone, an HTML or a
  PDF reader's at its first read. A BIFF3 or BIFF4 workbook under `Sheet`, which only its body reveals, raises
  `ReadError` so as it is read (`a BIFF3 workbook reads through xlrd: install flatread[excel]`).

A stage holds its own copy of each collection it is built with, so a list changed after the reader is built changes
nothing the reader reads: a sequence as a tuple, a set as a frozenset, and a mapping as a read-only copy (`Given`'s
values, `Xml`'s, `XmlRecords`' and `Sdmx`'s namespaces), shown as a dict, equal to one and hashed by its items. A
stage whose settings are hashable is hashable, where `Headers(lacking=[...])`, `Titled([...])`, `Given({...})` and the
like were not.

**Reads that went wrong silently, and errors that named the wrong place, read right.** A review of 1.0 found each
of these; a body read before to the right rows reads to the same rows:

- **A CSV's blank line** is `Csv(blank_rows=...)`'s, as a sheet's empty row is `Sheet`'s: `"refuse"` (the default)
  raises `ReadError` naming its line, `"drop"` reads it as no row, and `"keep"` as a row of no values. A one-column
  file read it as a row of `None`, and a wider one raised `RaggedRowError`. `Cut` and `Found` still drop it, and a
  `Noted` table still ends at it. A `Lines` grid carries the rule (`blank_rows`), as a `Cells` grid does.
- **`Csv(closing=...)`** drops the closing separator as the native splitter reads each row, so a separator in a
  quoted cell is the cell's (`"x,\ny"` lost its comma under `"sometimes"`), and under `"always"` a quoted cell
  spanning lines raises `RaggedRowError`, as its docstring said. On a 4.4 MB body it reads in 8 ms, as a file of no
  closing separator does, where it took 111 ms (`"always"`) and 29 ms (`"sometimes"`).
- **`Text(universal_newlines=True)`** reads UTF-8 alone, as `Text()` does (a legacy encoding is `Transcoded`'s), a
  byte order mark off, and ends a line at `\n`, `\r\n` and a lone `\r` alone: a form feed, U+2028 or a cp1252
  ellipsis is its line's character, where `str.splitlines` broke the line there and a cp1252 body read as latin-1.
- **`Text` and `Fixed`** read a line holding a NUL, as its character (a fixed-width extract's padding), where they
  raised `EncodingError` with polars' advice.
- **`Format("...%f")`** reads `%f` as Python writes it, six digits (chrono's `%6f`), where polars' chrono read nine,
  so a reader built and then refused every cell Python writes. A `Format` that does not read back the sample it
  writes, or reads it on another day (`%M:%S` for a time of day, `%d %b` for a date, read in the year 1), raises
  `LayoutError` when the reader is built. `Format`'s docstring says its formats are chrono's dialect, and that a
  month's name is matched as written.
- **A zip's folder entries** (`2026/`, as `zip -r` and `shutil.make_archive` write them) are no members of `Zip`,
  `Zip(every=True)`, `Zip(members=n)` or `stream_zip`: `every=True` refused every such zip, and `members=` counted
  the folder.
- **`Zip(bare=True)`** raises `CorruptArchiveError` for a body that opens with a zip's first record but will not open
  (a download cut short), as a plain `Zip` does, where it read the body as the bare file and raised `EncodingError`.
- **A label two fields share** (a header writing `%` twice) is shown as written in a date's or a flag's error, in
  `ReadError.label` and in the `Column` a cleaner is handed, where its later column's internal name (`%\x001`)
  leaked.
- **A heading over a record column** (a link, a title) is no group of the keys right of it, under a `Long` of several
  keys: a key column with no heading of its own, which `Cut(above=...)` stacks under the record's, is its label alone,
  so a pattern of the key's group refuses it (`the header's columns ['a'] are not keys`), as 7.x's `GroupedSheet`
  refused it, where the record's heading was read as the key's group. A `Long` of one key reads its whole header as
  stacked, as before.
- **An `AsWritten()` field reads each cell as written under every finder**: a cell of spaces is that text, and a
  word for no value that word, under `Cut` and on a sheet too (under `Header` or `Cut`), where `Cut` and the sheet's
  grid blanked them first and the field read `None`. The engine blanks every other field's, as before. A cell of
  spaces alone is still empty to the rules of a row (a sheet's empty row, its header's extent, a title's text, a cut's
  rows): a sheet's keeps its text and no kind (`Cells.kinds`), as a format of one's own may mark one.
- **A PDF body of whitespace alone** raises `EmptyBodyError`, as every format's empty body does, where pdfminer's
  refusal of it was a plain `ReadError` (`the body is not a readable PDF: No /Root object!`).
- **A PDF's content stream counts against the 128 MiB its streams may decode to each time a page or a form draws
  it**, where pdfminer decodes a stream once and keeps its bytes, which each page drawing it parses again: a 3 KB body
  whose ten pages drew one deflated 1 MB stream took 13 s, 1.3 s a page more however many pages, within the cap. The
  refusal says so: `the PDF's streams decode to more than 134217728 bytes, a page's or a form's each time it is drawn`.
- **`Transcoded` reads UTF-16 only from a body opening with its byte-order mark, however it is spelled**
  (`"UTF-16"`, `"utf_16"`, `"U16"`: by its codec's name), where `"utf-16"` alone held to it and another spelling read
  a cp1252 body of an even count of bytes as UTF-16, its text mojibake.
- **An HTML cell's text is the text its page renders**: its runs as written, a `<br>` a space, each run of
  whitespace one space and the ends stripped, so `Salt <b>Lake</b> City` reads `Salt Lake City` and `New<br>York`
  `New York`, where the runs were joined stripped of their spaces (`SaltLakeCity`), as bs4's `get_text(strip=True)`
  and 7.x's `pages.cell_text` joined them. A header's cells, a record's heading and `extend.cell_text` read so too. A
  no-break space inside the text stays U+00A0, and a cell of a number, a date or a boolean that markup splits is
  still refused.
- **A message counts one in the singular**: `row 2 has 1 field`, `not 1 member`, `the body has 1 row`.
- **An error names the right place.** A value a trailer's or a title's group states, of a type its field refuses, names
  the trailer's or the title's row, where it named row 1. One no row states, a part's name's, is named by what states
  it, with no row (`the 'stamp' value '20261340' of the part's name is not a date written %Y%m%d`), where it was the
  `'stamp'` cell of row 1; a given value is refused when the reader is built (above). `ReadContext.stated_at` holds
  where each value was stated, its row or what states it, the one place a stage of one's own records one's origin (one
  it records none for is `the stated values`). Every other error of a stated value names it so too: no value where every
  row holds one, one outside its `Literal` or a `Meta` bound, and NaN or an infinity, where each named the table's first
  row (a `Cell`'s names its cell's row). A body that is its trailer alone raises `UnknownLayoutError`, its header
  missing, where it said the body was cut. `Observations` names the body outside a zip, where it said `None`, and the
  observation's row and column. Each error whose message names a row or a record sets `ReadError.row`, and `label` where
  it names one: the CSV tokenizer's (the row by its first line), `Html`'s and `HtmlRecords`' text runs, `HtmlRecords`'
  elements and headings, an HTML table's ragged row, and `Xml`'s and `XmlRecords`' records.
- **A period of the year 0** (`0000` under `Format("%Y")`, `0000Q1` under `%YQ%q`) is refused, naming its cell, as a
  date of the year 0 is, read in the native core or in polars: a period's year is its four digits, and no date of
  Python's is in the year 0, so the frame read `0000-01-01` and the rows raised a bare `ValueError`.

**One way to say each thing.** A second review of 1.0 found one idea spelled several ways, and rules some stages
kept and their peers did not. Each is one now; a reader that spelled it another way changes so:

- **A stage's settings are keyword-only**, but for the one required setting of a stage that has one, which may come
  first, unnamed: `Trailer(pattern)`, `Titled(titles)`, `Sectioned(pattern)`, `Report(line)`, `Found(key)`,
  `Long(keys)`, `Given(values)`, `Zip(member)`, `Transcoded(encodings)`, `Pdf(records)`, `Layout(row_gap)` and
  `HtmlRecords(record)`. `Header(3)` is `Header(header_row=3)`, `Noted(3, "undated")` is `Noted(header_row=3,
  ends="undated")`, `Headers([...])` is `Headers(lacking=[...])`, `Zip(member, True)` is `Zip(member, bare=True)`
  and `Derived(inner, shape)` is `Derived(inner=..., transform=...)`, where fifteen stages took every setting by place
  and their peers none.
- **`Html(table=...)` is `Html(selector=...)`**: `table` is a table finder everywhere else.
- **`Sdmx(prefixes=...)` is `Sdmx(namespaces=...)`**, as `Xml`'s and `XmlRecords`' are, and `Sdmx(data_set_id=...)`
  is `Sdmx(id_attribute=...)`, the data set element's attribute that holds its id. `Sdmx`'s docstring says what it
  and `series` are.
- **`Keyed(key_field=...)` is `Keyed(key=...)`**, as `Found(key=...)` names its field.
- **`Long(key=...)` is `Long(key_text=...)`**, as `key` names a field in `Found` and `Keyed`. Its default,
  `re.Match.group`, gives the match's whole text, as before: a `Long`'s `repr()` and `help(fr.Long)` show it by name,
  where they showed a lambda's address, and a `Long` equals itself after a round trip through `pickle`.
- **`Derived(shape=...)` is `Derived(transform=...)`**, as `shape` is a `Shaper` on `Reader`.
- **Every kind of stage's build-time check is `check(columns, stages)`**, which the reader calls when it is built:
  a format's and a shape's took `(columns, table)`, a table finder's `(columns, format)` (`check_layout` before
  that), and a header rule's `(columns, required)`, which a rule had to define. `stages` is the reader's stages,
  read-only (`flatread.extend.Stages`: its `format`, `table`, `shape` and `source`), and a rule reads whether a field
  holds a value on every row as its `Column.required`, where it was handed those fields. A source, a cleaner and a
  records stage may define one too, which `Transcoded`, `Zip(source=...)` and `Pdf` hand on, as `Given`, `Beside`,
  `Sectioned` and `Trailer` hand their finder's on. A shape sees the format: `Keyed` under `Sheet` raises
  `LayoutError` when the reader is built, where it built and raised at the first read. `Report`'s check of a read's
  lines is `check_lines(read)`, where it was `check(read)`: a report of one's own overrides `check_lines`.
- **`Observations(number=...)` takes a compiled pattern**, `re.compile(r"-?[0-9]+(?:\.[0-9]+)?")` by default, as
  every other regex setting does, where it took a `str`. It is fullmatched as before.
- **`Zip(member)` and `stream_zip(chunks, member)` take a `str`**, the member's whole name exactly, as
  `Sheet(sheet=...)` takes a sheet's, beside a compiled pattern its whole name fullmatches: `Zip("data/x.csv")`, where
  a `str` raised `LayoutError` and a name needed `re.compile(re.escape(...))`. `Zip(every=True)` names its members by
  a pattern. `stream_zip` takes its member first, as `Zip(member)` does, where it was keyword-only
  (`stream_zip(chunks, member=...)` still reads).
- **`Sectioned` fullmatches its pattern**, as every other stage that matches a line does: a row opens a table where its
  raw text fullmatches the pattern, where one opened where the pattern matched the text's start
  (`re.compile(r'"STUB_1",')` is `re.compile(r'"STUB_1",.*')`). polars' engine finds those rows in one pass, where
  Python's matched each row in turn, and Python's still reads a pattern polars' might read otherwise (a flag, a
  look-around): 200,000 rows read in 11 ms, as `Header` reads them in 10, where they took 32 ms.
- **A pattern means what Python's `re` means wherever a read matches it.** `Keyed(cell=..., key_cell=...)`,
  `Observations(number=...)` and msgspec's `Meta(pattern=...)` were read by polars' regex engine as written, so
  `[[a]]`, `\<` and `x{1, 2}` read otherwise than Python reads them, `\s` held no U+001C to U+001F, and a look-around
  or a flag raised `LayoutError` when the reader was built. Each now reads as Python's `re` reads it: `Keyed` finds
  what `finditer` finds, `Observations` fullmatches, and a `Meta` pattern is searched as msgspec searches it, so a
  read refuses what msgspec's own validation refuses (`Meta(pattern=r"^x{1, 2}$")` takes `x{1, 2}` and refuses `xx`,
  where a read took `xx` and refused `x{1, 2}`). polars' engine still reads each at once where it reads the pattern as
  Python's does, and Python's reads the rest one by one: a look-around, a flag, a `\d`, `\w` or `\b` beside text that
  is not ASCII, and a `Keyed` cell that may match no text. 200,000 cells held to two `Meta` patterns read in 12 ms,
  where they took 15 ms.
- **`Found` vouches for no table of no rows**: a header alone raises `EmptyBodyError`, as under every other finder
  that reads a header, unless the reader takes a table of none (`Reader(empty=True)`), where `Found` alone took it.
- **`Long(needs_rows=...)` is gone**: the reader's `empty` judges the table its finder found, before a shape reshapes
  it, summed over a read's parts (`Zip(every=True)`, `Sheet(every=True)`), so `EmptyBodyError`'s "a header and no
  rows" is true wherever it is raised. A header and no rows under `Long` is refused unless the reader takes a table
  of none, as `needs_rows=True` refused it; a wide table of rows whose every value `Long(empty_cells="drop")` drops is
  an answer of no rows, where a reader that takes none refused it as a header and no rows.
- **`Observations(date_format=...)` is gone**: the period field's own type and `Format` read the period, as any
  field's do, `%q` included, where `date_format` restated the field's `Format` and read no quarter. A period its
  field refuses raises the engine's error, naming its cell and row; a status, a number or a no-value marker
  `Observations` refuses still names the observation. `Observations(period=...)` is gone too: `Observations` reads no
  period, so its struct may hold none, where a struct of no column `period` named was refused when built.
- **`Preamble`, `Noted`, `Titled`, `Cut` and `Found` take `strip`**, as `Header` does: each header cell is read
  stripped of its whitespace, where only `Header` took it (`Preamble(strip=True)` was a `TypeError`). `Preamble`
  matches its label against the stripped first cell, and `Found` strips a cell before `heading` folds it. A
  `Trailer`'s header is its finder's to strip: `Trailer(pattern, table=Header(strip=True))`.
- **The extension surface is declared.** Each protocol's docstring names the members beside its methods that the
  reader reads off a stage: a `TableFinder`'s `header`, `by_name`, `spills` and `check`; a `Parser`'s `exact`,
  `moments`, `decodes`, `links` and `check`, and `every`, `stated` and `each`, as a `Source`'s; a
  `HeaderRule`'s `by_name` and `heading`; a `Shaper`'s `check`. A finder of one's own over `Header(header=Named())`
  that declares its `header` reads a `Label`'s alternatives, as the docstring says. `flatread.extend` exports
  `table_header`, `table_cells` and `cell_text`, the helpers an `Html` subclass lays a table out by, each loading the
  HTML parser on its first use, and `Root`, the root an `XmlRecords`' namespaces callable is handed, where each was
  private to `flatread._html` or `flatread._markup`.
- **A `Table`'s frames agree**, its kinds', floats' and moments' columns its text's, in order, and its rows as many
  as its numbers: a table built otherwise raises `LayoutError`, naming the frame, where a finder or a header rule of
  one's own that renamed a sheet's table's text alone (`dataclasses.replace(table, cells=...)`) made the engine raise
  polars' `ColumnNotFoundError`. `Table.renamed` and `Table.selected` rename and pick a table's columns in every frame.
- **A source's or a format's `each` may return its parts as any iterable**, a list or a tuple, where the reader
  called `close` on it and raised `AttributeError`; one that has `close` (a generator) is closed as before. A body of
  no parts raises `EmptyBodyError` (`the source found no part in the body`), or reads as no rows under `empty=True`,
  where it raised `the body is a header and no rows`, and polars' `ValueError` under `empty=True`.
- **`Lines.slice` and `Cells.slice` are Python's slice**, a negative start counted from the end, as their docstrings
  say: `slice(-2, -1)` is the last row but one, where it read the last two.
- **`flatread.extend` exports `records_of`**, the grid a format that knows its labels returns (a document's records),
  where it was private to `flatread._stages`. `Pdf`'s docstring says that its first read replaces three of pdfminer's
  stream decoders for every caller in the process, each pdfminer's own outside a flatread read.
- **`Text` and `Fixed` take `blank_rows`**, as `Csv` and `Sheet` do, carried on the grid and held by every finder that
  reads a table's rows to its end: `"refuse"` (the default) raises `ReadError` naming its line, `"drop"` reads no row,
  and `"keep"` a row of no values. A fixed-width blank line refused raises that `ReadError`, a CSV's, where it raised
  `RaggedRowError`.
- **`Report(blank_lines=...)` is gone**: a report reads its blank lines by its format's `blank_rows`.
  `Text(blank_rows="keep")` hands one to the patterns, as `blank_lines="read"` did, `"drop"` skips it, as the old
  default did, and `"refuse"`, now the default, raises naming its line: a report laid out with blank lines reads under
  `Text(blank_rows="drop")`. A report's blank line is one of whitespace alone, as a printed report's is and as before,
  where every other finder's is an empty line: a one-column CSV's line of spaces is that text.
- **`Cut`, `Found` and `Noted` refuse a format whose `blank_rows` is not `"refuse"`** when the reader is built, as
  `Csv(quote=None, misquoted=True)` is refused: each decides its table's blank rows itself (`Cut` and `Found` drop
  them, a `Noted` table ends at one), so the format's rule would never be read. `Sheet`'s docstring listed `Noted`
  among the finders that hold it. A format of one's own states its rule as `blank_rows`, which `Parser`'s docstring
  names.
- **`Trailer(pattern, table=...)` hands the rows above its trailer to a table finder**, `Header()` by default, as
  `Given`, `Beside` and `Sectioned` hand theirs on, where it read a header of its own: `Trailer(pattern,
  header=Named(), strip=True)` is `Trailer(pattern, table=Header(header=Named(), strip=True))`. A table below titles
  and closed by a trailer reads under `Trailer(pattern, table=Titled([...]))`, where no finder read one (`Titled`
  raised `RaggedRowError` at the trailer), and one below a title row under `table=Header(header_row=2)`, where
  `Trailer(header_row=2)` was a `TypeError`. The trailer states its groups beside its finder's fields, counts the rows
  its finder finds and vouches for a table of no rows, as before; a body that is its trailer alone is a table of none
  under `table=Headerless()`, as a `Headerless` table below a narrower grid (`skip=` past a one-cell line) now is,
  where it raised a bare `ValueError`. The trailer is the last line holding text, and a blank line after it is as its
  format's `blank_rows` says: `"refuse"` raises `ReadError`, naming it, and `"drop"` or `"keep"` reads the table,
  where a body ending in one said it was cut, naming the blank line. A `Trailer` as its table, or under a `Given`,
  `Beside` or `Sectioned` that is (a `Report` reads several lines of framing), or a field the trailer and its finder
  both state, raises `LayoutError` when the reader is built.
- **`Zip(member, source=...)` reads a zip in a zip**, its source opening the body first, as `Transcoded(encodings,
  source=...)`'s does: `Zip("data.csv", source=Zip("inner.zip"))`, nested as deep as the zips are, where only
  `stream_zip(nested=True)` read one, a level deep. The member a read notes (`ReadError.member`) is then its path
  through the zips (`inner.zip/data.csv`), and an error about a zip held in another names it (`the zip's 'inner.zip'
  holds 0 members named 'data.csv'`). A source read part by part raises `LayoutError` when built, as under
  `Transcoded`, and so does `every=True` with a source: a zip's parts are the body's own members. So does a
  `Transcoded` source under it, at any depth, which decodes a zip's bytes as text (`Transcoded(encodings,
  source=Zip(...))` decodes the member), and a format that decodes its own bytes refuses a `Transcoded` anywhere in
  its source chain, not only as its source.
- **`Found(section=..., section_field=...)` take `None` for no sections**, where they took `""`: a section's prefix is
  text its rows open with, so `section=""`, which every row opens with, raises `LayoutError` when built.
- **`Text(splitlines=...)` is `Text(universal_newlines=...)`**: it ends a line at a lone `\r` too, as Python's universal
  newlines do, and at no other character `str.splitlines` breaks at (a form feed, U+2028).
- **`Sheet(text_numbers=...)` is gone**: a number field whose sheet cells may be text is marked `NumberText()`, as
  `AsWritten()` replaced the reader's `as_written`, where the sheet-wide switch said for every number field what the
  marker says for one: `Sheet(text_numbers=True)` is `NumberText()` on each of its number fields.
- **A field marker is a frozen dataclass**, as a stage is: `Label`, `Format`, `Joined`, `Flag`, `Span`, `Link`,
  `Annotation` and `Cell` were NamedTuples, which took every setting by place, iterated as tuples and equaled them
  (`Link() == ()`). Each equals a marker of its kind and settings alone and hashes, a setting given as a list held as
  a tuple (`Flag(true=["Y"], false=["N"])` hashes, and the reader refuses it when built), and takes its one required
  setting first and every other by name, as a stage does: `Flag("Y", "N")` is `Flag(true="Y", false="N")`,
  `Label("Name", ("Title",))` is `Label("Name", alternatives=("Title",))`, `Joined("Year", "-")` is `Joined("Year",
  separator="-")`, and `Format("%H:%M", "UTC")` is `Format("%H:%M", time_zone="UTC")`. `Span(0, 4)` takes its range
  first, as `slice` does, and `Numbered("file")` its one setting. `Format`'s first setting is `format`, where it was
  `strptime`: a format is chrono's dialect, which polars names a format, not `strptime`'s.
- **`help()` names each export by the module that exports it**: `flatread.Csv`, `flatread.extend.TableFinder`,
  where `help()`, a class's `repr()` and a signature named the private module defining it (`flatread._stages.Csv`,
  `flatread._model.TableFinder`), and a stage pickles by that name. The HTML helpers' signatures name
  `flatread.extend.Element`, the one alias of scrapling's `Selector`, where they named one of their own.
  `inspect.getsource` finds no source for a protocol now, as it found none for a stage.
- **A setting's default is shown as itself**: `Trailer`, `Given`, `Beside` and `Sectioned` show `table=Header()`, and
  `Xml`, `XmlRecords` and `Sdmx` `namespaces={}`, a read-only mapping, where `help()` showed `<factory>`.
- **`Annotated[T, ...] | None` is read as `Annotated[T | None, ...]`**, as msgspec reads it: the field may hold no
  value and its markers are its own, where the reader raised `LayoutError` (`the field 'rate' is a Annotated, which
  no column reads`).
- **`header_row` and `skip` count the file's rows, as an error numbers them**: `Header(header_row=n)`,
  `Cut(header_row=n)` and `Noted(header_row=n)` find their header in the row an error calls row *n*, and
  `Headerless(skip=n)` drops the rows numbered 1 to *n*, where each counted the grid's rows, so a CSV row whose quoted
  cell ran over two lines put the header a row below the one named: `Header(header_row=3)` read row 4 of a file whose
  title runs over lines 1 and 2. A header row no row starts at, a line inside such a row, raises
  `UnknownLayoutError`; under `Sectioned`, a section's rows count from its first. An error of a `Cut`'s header names
  its row in the file, where it named its place in the grid.
- **`Sdmx(series=...)` is a prefixed element name**, as `root`, `data_set_element`, `observation` and `annotations`
  are, its prefix bound by `namespaces` to the series' key family: the Federal Reserve's G.20 message binds `kf` on its
  TERMS data set to `http://www.federalreserve.gov/structure/compact/G20_TERMS`, so its reader takes
  `series="kf:Series"` and `namespaces={"kf": ...}`, where `series` was a local name matched in any namespace,
  `"Series"` by default. `series` has no default: each data set binds its key family's own (`DSR_DSR` for the DSR
  release's). A `Series` of another namespace, or of a prefix the message binds to none, is no series, and is refused
  as any other element there is.

**A sheet is read in one parse, by flatread's native core.** calamine, in Rust (`rust/sheet.rs`), reads each cell's
kind, text and value at once, where fastexcel loaded a sheet three times for its grid (its text, floats and booleans),
four with a column of dates, and once more first for a typed read of a header and its rows. On a 50,000-row sheet the
grid reads in 44 ms where it took 82, 56 ms where it took 151 with a date column, and a header and its rows with a date
column read in 59 ms where they took 158, an empty cell among them or not. A `Sheet` reads an `.xlsx` and an `.xls` with
no extra installed: the `excel` extra is xlrd alone, imported only to read a BIFF3 or BIFF4 workbook, and fastexcel and
`polars[calamine]` are gone. `Sheet.typed` reads the grid a reader read (`Sheet.typed(grid, dtypes, null_values)`), not
the body. A sheet reads as it did, but for these:

- **An error cell** (`#DIV/0!`, `#N/A`) is refused, naming its cell, its error and its row (`ReadError.row`), unless
  one of the reader's `null_values` is its text, which reads it as none, wherever the sheet holds it. It read as an
  empty cell: a `float | None` field's `None`, without a word. A BIFF3 or BIFF4 workbook's is refused alike, by the
  same message, where it read as its error's text (`#N/A`).
- **A number cell's text** (an `AsWritten` field's) is its shortest round-trip text, `123456789.12345679`, where
  fastexcel's text of nine decimals was kept when it read back exactly, though longer (`123456789.123456791`).
- **A date or time cell under a zoned field** (`Format(..., time_zone="America/New_York")`) is its wall time in that
  zone, as a text cell's is: noon reads as noon in New York, where it read as noon UTC, 07:00 there. A wall time a clock
  change skips or repeats raises `ReadError`, as a text cell's does.
- **A date cell of no date** (a year past 9999 or before the year 1, a serial of NaN) is refused, naming its cell, as
  xlrd's reading of a BIFF3 or BIFF4 one is, wherever the sheet holds it: one past 9999 read as its text
  (`+10113-09-19 00:00:00`), and one far out of range made calamine panic.
- **A cell written empty** (`<c r="AA2"/>`) is no cell of a sheet's span: the span bound is the cells', so a sheet is no
  longer refused for an empty cell far past its others.
- **An `.xls` is bounded by the records calamine reads.** Each sheet is read for its bound from the place its
  BOUNDSHEET record gives, where the records were read in turn, which missed a sheet placed inside another record, and
  a MULRK's run and a formula's STRING are placed as calamine places them. Sheets spanning past 2^23 cells in all
  (calamine builds every one as it opens the workbook) are refused, as are sheets whose records overlap. Each let a
  small crafted file make calamine build gigabytes. The workbook stream is read by cfb, as calamine 0.39 reads it, and
  walked in the native core, word for word the Python it ports, which a hypothesis test holds it to: a million-cell
  sheet's in 6 ms, where Python's took 220, and a sheet's read end to end in 53 ms where it took 283.
- **Nothing calamine reads as it opens an `.xlsx` reserves room by a count the file states.** Its shared strings
  part's `uniqueCount` has calamine 0.39 reserve room for 8,192 strings at most (0.38 reserved room for as many as it
  said, unchecked: a 2 KB workbook counting 4 billion reserved 96 GB), its zip's central directory is held to the
  file's own size by the zip crate, its relationships, styles, workbook and defined names grow only by what they hold,
  and its sheet's cells are streamed, the sheet's `dimension` reserving nothing.
- **A sheet's span is held to what a read spends on a column**, as a CSV's grid is, as each cell is read: its rows, each
  column counted as 704 cells more, the 11 KiB a read spends on a filled sheet column (its grid some 4 KB of it, the
  header's finding and a long table's stacking the rest), at most 4 cells a byte of the workbook (2^20 for one under
  256 KiB). A few cells far apart span a grid a read spends that on before any finder reads it: a 2 KB workbook of two
  cells 16,384 columns apart took 212 MiB under `Header` and 426 MiB under `Cut`, and is now refused as its cells are
  read, holding under 1 MiB. The 33 sheets of the 17 publishers' workbooks measured take at most 2.5% of the bound. A
  sheet of 2,000 numeric columns reads from 21 rows (50 rows of them, 0.9 MB, take 43% of the bound and read in 51
  MiB), and one of 16,384 columns over 100 rows (15 MB) takes 23%.
- **A workbook's sheets hold at most 256 bytes of text a byte of it**, 16 MiB under 64 KiB, counted as each cell is
  read and refused naming the cell that passes it, before the grid holds it: each cell's text twice (its column's and
  its row's raw text), a number's at most. A shared string is held once and is the text of every cell naming it: a
  105 KB workbook naming one of 10,000 characters 20,000 times took 386 MiB, and is now refused at its cell A1343,
  holding under 1 MiB. Over 30 workbooks measured the text is at most 3.2 bytes a byte (a publisher's, counted so), and
  a sheet repeating one note of 1,000 characters on each of 50,000 rows 118. An `.xls`'s shared strings are held to
  the same bound before calamine opens it, which copies them into each cell (below).
- **A sheet's grid costs a column what its cells hold.** The native reader built each column's text, kinds, numbers
  and moments in builders of its own, a string view builder taking a block of 16 KiB for a column's first text past
  12 bytes, and polars took in each as an Arrow column of its own: a column of text cost some 18 KB, and 33 KB with
  the four frames and the rows' text, before a finder read a cell. The sheet's cells are now read into one Arrow
  column each, which the frames' columns are slices of, beside the rows' text, built in the native core: a filled
  column's grid costs some 4 KB, and a read under `Header` some 11 KB where it took 36 (a 3-row sheet of 3,000 text
  columns read in 68 ms where it took 179). A header's columns are named in place, and a table's empty rows sought
  only where no column holds a value in every row.
- **An `.xlsx`'s parts are held to the bytes they inflate to, and its shared strings to the strings they hold.**
  Each part calamine reads, as it opens the workbook (its relationships, shared strings, theme, styles and workbook
  part) and as it reads a sheet (the sheet's own), is refused past 1 GiB, the cap flatread holds a zip's member to, as
  its zip declares it, before calamine reads it: zip 9 holds calamine's read of it to that size. The shared strings
  are refused past 2^23, counted as they inflate where their size could hold more, so a bomb of empty strings
  (`<si/>`, some 200 million to the megabyte of file) is refused before calamine builds them.
- **calamine 0.39.0 and zip 9.9.0** replace 0.36.1 and 8.6.0, which RustSec's advisories cover: eight on zip 8.6.0,
  each fixed in zip 9.0.0 or 9.0.5, among them the five GitHub's carry (GHSA-m665-v7pm-7grj, critical, and four more),
  one on calamine before 0.38.0, RUSTSEC-2026-0436 (its compound document reader's panic on a directory entry cut
  short, and its unbounded DIFAT, both of which flatread's bound refused), and one on calamine before 0.39.0,
  RUSTSEC-2026-0628 (its `.xls`, `.xlsb` and `.ods` readers' panics and unbounded allocations). Rust 1.89 builds the
  native core. zip 8 inflated a deflated part to its end, whatever size its zip declared: a 16 KB workbook whose
  shared strings part declared 100 bytes inflated it to 10 MB, 2 million strings, each built; zip 9 fails a read past
  the declared size. Of an `.xlsx`, calamine 0.38 refuses a boolean cell of a value other than 0, 1, true or false
  (`ReadError`), where any value but 0 read as true; decodes a formula's string value's `_xHHHH_` escapes; reads a
  1904 workbook's dates in 1904's days where its `extLst` holds Excel 2013's `x15:workbookPr`, where they read four
  years and a day early; reads the workbook part `_rels/.rels` names, whatever its name, and the theme's colors, as it
  opens a workbook; refuses a zip naming a part twice or whose local header differs from its central one; and reads an
  error cell of a newer error (`#SPILL!`, `#CALC!`) or of one it does not know as that error, refused naming its cell
  unless a word for none names it, where it refused the sheet. Of an `.xls`, it reads the compound document by the cfb
  crate, which refuses a document out of the format's order where calamine's own reader read it, and reads some it
  refused; finds the `Workbook` or `Book` stream in any case; skips an embedded chart's records inside a sheet,
  reading the sheet's own past them; reads a sheet whose DIMENSIONS record is 16 bytes, as some writers pad it, where
  it refused it; and decodes a BIFF5 workbook's text in a multibyte code page (Shift JIS, GBK, Big5), where it garbled
  it; and reserves room for 8,192 cells at most by a sheet's DIMENSIONS, so a sheet declaring past 2^23 cells is read,
  where it was refused. The bounds before calamine read each part and record as it does, and a compound document's
  header no longer has calamine reserve room by its counts, so a header counting past what it holds is read. Its
  `.xlsx` read is some 20% slower than 0.36.1's: 50,000 rows in 41 ms where they took 34; an `.xls` opens in 15 ms
  where 0.38 took 24.
- **A cell past Excel's last row or column is refused**: past `XFD1048576`, the last of 1,048,576 rows by 16,384
  columns, where no workbook holds one (an `.xlsx`'s by calamine 0.39, "column number overflow"). The grid sized its
  columns by a cell's place, the span bound reading only how far apart its cells lay: a 1.7 KB `.xlsx` of one cell at
  `UVXWK1`, column 10,000,000, took 380 MiB, and one near 2^32, where calamine's reference arithmetic wraps, would
  have taken some 137 GB. A cell at `A8388608` made a grid of 8 million rows, 789 MiB; it is refused at once.
- **An `.xls` whose DIFAT lists a FAT sector twice is refused.** calamine reads a FAT sector each time the DIFAT lists
  it, as the bound read it: a 264 KiB document listing one sector 65,581 times built a FAT of 269 MB, 282 MiB in all
  before the bound refused the chain it looped in, and a 520 KiB one took 540 MiB; each is refused at once, in 26 MiB.
  A compound document lists each of its FAT's sectors once. cfb, which calamine 0.39 reads one by, reads a FAT sector
  as often too, so the bound still refuses one listed twice, the zeros some writers pad a DIFAT with dropped first, as
  cfb drops them.
- **An `.xls`'s shared strings and shared formulas are held to 256 bytes of text a byte of it** (16 MiB under 64 KiB),
  before calamine opens it: each cell naming a shared string its text twice, as calamine copies it into the cell and
  the grid copies it again, and each cell of a shared formula the formula's bytes, which calamine 0.39 decodes for
  each cell it covers. A 293 KB `.xls` naming one string of 8,000 characters 20,000 times opened in 159 MiB and read
  in 321 more; it is refused before calamine opens it. The shared strings are decoded as calamine decodes them, by the
  workbook's code page, on into their CONTINUE records. A 946 KB one of 30,000 cells sharing a formula of 7.8 KB opens
  in 241 MiB under 0.39 (5 under 0.38), within the bound; a formula's text past its bytes (a defined name's, by a
  five-byte token) is not counted.
- **A workbook read sheet by sheet (`every=True`) is held to 2^23 cells in all**, its sheets' grids spanning past them
  refused (`ReadError`, naming the sheet), as an `.xls`'s sheets are as it opens. Each sheet was held to the cap
  alone: eighty sheets of two cells 2^23 rows apart took 17 s and 3.3 GB from a 25 KiB `.xlsx`.
- **A sheet's grid holds its kinds a byte a cell.** A sheet's `Cells.kinds` is an Enum of the `Kind` values, compared
  as their text as before, where it was a String column of 16 bytes a cell: a grid of 2^23 cells, the bound, reads in
  546 MiB where it took 633, the native core's share 34 bytes a cell where it was 49. A stage of one's own comparing a
  sheet's kinds with text reads as before; one calling `.str` on them casts them to text first. The native core copies
  a workbook's body once, where it copied it twice, and reads an `.xlsx`'s zip directory once for its sheets, where
  each sheet read it again: 4 ms a sheet, of a zip of 20,000 members.
- **A panic opening a workbook read sheet by sheet is a `ReadError`**, as one reading a sheet is. `Sheet(every=True)`
  opens the workbook through calamine as its parts are listed, outside the guard each part's read is in, so a panic
  there escaped as pyo3's `PanicException`, a `BaseException`; the parts' listing, a workbook's or a zip's, is now in
  the guard too.
- **An empty body under `Sheet`**, or one of whitespace alone, raises `EmptyBodyError` ("the body is empty"), as every
  format's does, where it raised a plain `ReadError` of calamine's words (`Cfb error: Invalid OLE (0 bytes is too
  small ...`).

**`Sdmx` reads in the native core, with no extra installed.** An SDMX-ML message is read in Rust as it streams in
(quick-xml, held to what libxml2's strict parser refuses), each check made where lxml's `iterparse` made it: the same
rows, and each refusal of a message's layout in the same words. `Sdmx` needs no `xml` extra, which `Xml` and
`XmlRecords` still do. The benchmark's 1.5 MB message reads in 8 ms where it took 32, and a 65 MB message of a million
observations in 285 ms where it took 1.2 s. Where a read differs:

- **A message declaring a document type** (`<!DOCTYPE ...>`) is refused (`ReadError`), where lxml read its internal
  subset: its entities in attribute values and its attributes' declared types (an `NMTOKEN`'s spaces dropped) changed
  what the message read as, and SDMX-ML declares none.
- **A message declaring an encoding other than UTF-8** is refused (`EncodingError`), where lxml decoded it: SDMX-ML is
  UTF-8, and a UTF-16 message is refused as bytes that are not. A `Transcoded` source under `Sdmx` is refused as
  before, its `LayoutError` saying what `Sdmx` reads: a message's own bytes, as UTF-8.
- **A message of nothing but whitespace** raises `EmptyBodyError`, as every other format's empty body does, where
  lxml raised a plain `ReadError` for an empty one and `TruncatedFileError` for a blank one.
- **A message that is not well-formed XML** is refused in the core's own words (`the body is not well-formed XML: it
  ends inside a tag, line 1, column 570`), where it gave libxml2's. A message cut short is `TruncatedFileError`
  wherever it is cut, where libxml2 placed some cuts before the end (a plain `ReadError`) and read one inside a
  character as `EncodingError`.
- **The 1 MiB a message may hold outside its series** is counted to the byte, where lxml's reads of 32 KiB counted it
  a read at a time.

**A CSV's split is bounded by its body.** The native splitter refuses a body it could not split within bounds, as a
sheet's span and an SDMX message's header are bounded:

- **A body past 4 GiB** (4,294,967,295 bytes) raises `ReadError` before it is read, where the splitter's assertion
  panicked, raised as `the body made the reader's Rust code panic`: a cell's view reaches its text at a 32-bit offset.
  A `Text` or `Fixed` body holding a NUL, which the native splitter splits into its lines, is refused alike.
- **A grid holds at most 4 cells a byte of its body** (2^20 for a body under 256 KiB), its rows padded to the widest and
  each column counted as 512 cells, the 8 KiB a read spends on a column beside its cells (the splitter's builders,
  polars' frame, a header's finding and typing), and as 1,408 under `Cut` and 1,280 under `Noted`, which spend some 24
  and 20 KB on one; under `Titled`, `Preamble`, `Sectioned` and `Headerless` a read spends 9 to 10 KB, and under `Found`
  13. The row that widens it past is refused (`ReadError`, naming it) before the rows are padded to it, where every row
  was padded to the widest row's width: a header, a row of 10,000 commas and 10,000 short rows (29 KiB) held 1.7 GB
  before the finder refused the wide row, and 100 KiB of them would have held 20 GB; a row of 100,000 commas alone built
  a 330 MB frame, and 2 GB under `Cut`; and a 1 MB body of 380,000 columns built a 1 GB frame. Each is now refused in
  under 0.1 s, holding under 10 MB. A file of rows as wide as each other holds at most a cell a byte; of 6,793 text
  files read as CSV, none takes more than 6% of the bound, or 13% under `Cut`'s count, and a wide panel of daily prices
  (5,661 columns over 102 rows) takes 9%. A short, wide file reads to the bound: under 256 KiB, 2,044 columns in one row
  (744 under `Cut`), and past it a table of 3-byte cells of 47 rows or more, however wide (128 under `Cut`).

**A CSV is split a thread a core.** A body of 1 MiB or more is cut in a piece a core, each after a LF, and split on
its own thread as though a row starts there. Each cut is checked once the pieces are split: a row a cut fell inside (a
quoted cell over lines) is split again on, to the next row's start the pieces' splits share, so the rows, their line
numbers and a refusal are the body's split whole, as `tests/test_native.py` holds them, cut at every line's end too.
Quote parity cannot place the cuts: a quote inside an unquoted cell is its text, so `a"b,"c` LF `d"` quotes its LF
after two quotes. Each piece's batch reaches the native typing as it lies, where polars copied a frame's columns into
one chunk each as it handed them over. The benchmark's 3 MB body splits in 1.2 ms where it took 5.8, and reads to its
frame in 3.4 ms where it took 7.5; a 31 MB one splits in 10.5 ms where it took 57.7 (polars' own threaded read of it
takes 12.4), and reads in 22.8 ms where it took 69.7. A body whose every row holds a quoted cell over two lines splits
as fast: 49 MB in 18 ms where it took 76.

A tag's GitHub release now carries a wheel for each platform and the sdist (`.github/workflows/release.yml`), each
smoke-tested where it was built, so installing flatread needs no Rust toolchain. A tag off `main`, or one that differs
from `pyproject.toml`'s version, releases nothing.

`flatread.next` reads fixed-width text (`Fixed`), as 7.x's `FixedWidthFile` does: each field's cell at its `Span`.

`flatread.next` reads the `Joined` marker, as 7.x does: a date written across two columns, the field's own and the
one `Joined` names, its two cells joined by the separator and read as one text by its `Format` (a sheet's number cell
as its text). Both cells hold a value or neither; one alone raises `ReadError`. A header rule and a found table find
the second column by its label, and a header lacking the field lacks both columns.

`flatread.next` reads the `Cell` marker, as 7.x does: a sheet field that one cell states for every row (`Cell("I1")`),
read from the whole sheet before its table is found and typed by its kind as a cell of its column would be. A cell
outside the sheet is empty. The field takes no column, so no header names it. A `Cell` under any format but `Sheet`,
or an address Excel does not write, raises `LayoutError` when the reader is built. As for every sheet cell in
`flatread.next`, a text field's number cell needs `AsWritten()` and a bare date reads ISO 8601 text too.

`flatread.next` reads XML, as 7.x's `flatread.markup` does, both formats parsed by `parse_xml` (entities left
unexpanded, no network, a cut body refused). `Xml(root=..., record=...)` is 7.x's `XmlFile`: a root whose children
are records, each a run of leaf elements the struct's labels name, in order. `XmlRecords(root=..., record=...)` is
7.x's `NestedXml`: records an XPath finds from the root, each field's `Label` an XPath from its record to one node.
`namespaces` binds the prefixes their names and paths write; an `XmlRecords`' may be a callable given each body's
root, as 7.x's `_namespaces_of` override was (the root then named with no prefix). A table of no records is an
answer under `Reader(empty=True)`.

`flatread.next` reads the `NonFinite` marker (`flatread.fields`), 7.x's `_non_finite` as a field's own: a float field
marked `NonFinite()` takes NaN, the infinities and a number past a float's range as polars reads them (`nan`, `inf`,
`-Infinity`, `1e999`), where every other float field still refuses them. On a field that is no float it raises
`LayoutError` when the reader is built. A sheet's text cell `nan` is still no number cell. A file that writes them in
words of its own names them, as a `Flag` names a boolean's: `NonFinite(nan="NaN", inf="INF", minus_inf="-INF")` is
SDMX-CSV's `OBS_VALUE`, as 7.x's `SdmxCsv` checks it. Each word is read as its value, and any other text read as NaN or
an infinity (`inf`, `1e999`), or one the field names no word for, is refused as no number, naming the row, whether the
column is typed natively or in polars. A word polars reads as no value of its own (`nan="INF"`, `nan="NA"`, a padded
one), or words under `Sheet`, which stores its numbers, raise `LayoutError` when the reader is built. Two reads differ
from 7.x's `SdmxCsv`: `+INF`, which its check took, is none of SDMX's three words, so it is refused; and a refused cell
names its row in the file (the header is line 1), where 7.x's check numbered the rows below the header from 1.

`flatread.next` reads the `Carried` marker (`flatread.fields`), 7.x's `Carried` piece as a field's own: a group's label
written on its first row alone, each empty cell taking the one above it once cleaned and shaped, before it is typed (a
sheet's by its kind). A carried field still empty on the table's first row is refused as an empty cell. A `Cell` field
that is carried, or a carried field under a `Long` that drops its empty cells or runs key by key, raises `LayoutError`
when the reader is built.

`flatread.next`'s `Numbered` is a field marker, not a shape: a field no cell holds, each row's number, as `Cell` is a
field no column holds. `row: Annotated[int, Numbered(of="file")]` is the row's number in the file: its row in a
sheet, as 7.x's `_numbered` fills it, and its line in a text file, a row's first where a quoted cell runs over several
(7.x numbered a CSV's rows from its header line, as though no cell did, so a CSV's row after a cell over two lines is
one more than 7.x's). `Numbered(of="table", start=1)` is its place among the table's rows as its finder found them,
what `shape=Numbered("row")` read; a part of a table read in parts is a table of its own. Holding
no column, it composes with any shape: under a `Long`, a long table's rows read from one row of the file share its
number and its place, as 7.x's `LongFile` with `_numbered` reads them, and the header's own order is checked as it is
without it (`Numbered` reordered the table's columns into the struct's, so a header `Count,Name` read under it where a
reader without it refused it, and a column the struct does not read was dropped). A numbered field that is no int,
takes another marker or a second `Numbered`, has a `start` with `of="file"` or one of no whole number, or that a
finder states (a trailer's group, a given value) or a part's name names raises `LayoutError` when the reader is
built; a stage of one's own that states one on a read raises it there.

`flatread.next`'s `Zip` takes `members`, the count of members the zip holds where the format fixes it, as 7.x's
`ZippedFile._members` does: a zip of another count raises `UnknownLayoutError`, naming its members. Under `bare=True`
a body that is no zip, or a zip with no member matching, is the file itself, whatever it holds.

`flatread.next`'s `Zip` reads a table published in parts with `every=True`, as 7.x's `ZippedFiles` does: every member's
whole name fullmatches `member`, and each is read in name order as a file of its own, by the reader's format, table
finder, shape and cleaners, the typed parts concatenated and one member inflating at a time. A group of `member` named
for a field states that field on its member's rows, typed as the field, as a `Trailer`'s groups do. A zip of no member,
or of one of another name, raises `UnknownLayoutError`; an error inside a member names it (`ReadError.member`). A part
of no rows is an answer, and a table of none follows the reader's `empty`. A group naming no field of the struct, or a
field the table finder also states, raises `LayoutError` when the reader is built, as do `every` with `bare` and a
`Transcoded` over such a zip. 7.x's `_part`, a check per part, is not ported: a check of the read belongs after
`frame()` or `rows()`.

`flatread.next`'s `Sheet` finds its sheet by its place in the workbook too (`sheet=0`, the first, as 7.x's
`FoundSheet` reads it) and by a pattern (`sheet=re.compile(...)`, the one sheet whose whole name fullmatches it).
`sheet=None` stays the workbook's one sheet whatever its name (7.x's `OneSheet`). A workbook without the sheet (no sheet
of the name, none or several matching, too few for the place) raises `UnknownLayoutError`, as 7.x does for a sheet
it lacks; a missing name raised a plain `ReadError` from fastexcel's load before. A place below 0 raises `LayoutError`
when built.

`flatread.next`'s `Sheet` reads a table published a sheet a part with `every=True`, as 7.x's `EverySheet` does: every
sheet's whole name fullmatches the pattern `sheet`, and each is read in workbook order as a file of its own, by the
reader's table finder, shape and cleaners, the typed parts concatenated, as `Zip(every=True)` reads a zip's members. A
group of `sheet` named for a field states that field on its sheet's rows. A workbook of no sheet, or of one of another
name, raises `UnknownLayoutError`; an error inside a sheet names it in `ReadError.member`, where 7.x's opened its
message with it. A part of no rows is an answer, and a table of none follows the reader's `empty`, as a whole: 7.x's
reader of each sheet held its own rule. A group naming no field, or a field the table finder also states, raises
`LayoutError` when the reader is built, as do `every` with a sheet that is no pattern and a reader whose source and
format both read in parts.

`flatread.next`'s `Sheet` reads a BIFF3 or BIFF4 workbook (Excel 3 and 4), which calamine cannot open, through xlrd,
as 7.x's `BiffSheet` does: it is known by the record it opens with, so no option asks for it, and a zip of workbooks of
both kinds reads each by its own library. Each cell is of the kind xlrd reads (a number, a date, a boolean, text; an
error cell is refused, as an `.xlsx`'s is, above), its text as fastexcel would write it, under every table finder:
`Cut` is 7.x's `BiffSheet`'s cut. xlrd stays in the `excel` extra.

`flatread.next`'s `Sheet` says what an empty row inside its table is with `blank_rows`, as 7.x's `_blank_rows` does:
`"refuse"` (the default, as before) raises; `"drop"` reads it as no row; `"keep"`, a row of no values. It holds under
every finder that reads a table's rows to its end (`Header`, `Preamble`, `Titled`, `Trailer`, `Headerless`, and
`Beside` or `Given` over one), and each row keeps the sheet's number, so an error and `Numbered(of="file")` name the
sheet's own row. `Cut` and `Found` drop their empty rows, as before, and a `Noted` table ends at one, so each refuses a
rule other than `"refuse"` when the reader is built. A sheet's `Headerless` table now refuses an
empty row too, as 7.x's does, where it read a row of no values: `Sheet(blank_rows="keep")` reads it so. The grid
carries the rule (`Cells.blank_rows`, in `flatread.next.extend`).

`flatread.next`'s `Header` reads each header cell stripped of its whitespace with `strip=True`, as 7.x's `_strip`
does: a positional header of padded headings (EIA's) matches the struct's labels, a header rule reads the stripped
cells, and a `Long` shape's keys are them. A sheet's header was already read from its own row, a date or boolean
heading its text and a repeated one twice.

`flatread.next`'s `Headerless` reads a table of rows alone below rows it does not read with `skip=n`, as 7.x's
`header_row=n` with no `_header` does (GDPNow's ticker map, under an empty row 1): the rows numbered 1 to *n* are
dropped unread, and each row below keeps its number in the file. A count below 0 raises `LayoutError` when built.

`flatread.next` reads the `NumberText` marker (`flatread.fields`), 7.x's `_number_text` set as a field's own: a number
field marked `NumberText()` reads a sheet's text cell as its text's number, strictly, where each other number field
still refuses one. On a field that is no int or float, or under a format other than `Sheet` (only a sheet stores a
cell's kind), it raises `LayoutError` when the reader is built. 7.x read such a field's text by the format's own
`_value`, or as fastexcel coerced it; `flatread.next` reads it strictly.

`flatread.next`'s `Long` reads a value cell that is one of the reader's words for no value as empty, as 7.x's
`LongFile` does (it typed the wide table first): under `empty_cells="drop"` it is no row (EIA's dashes), where it was a
row whose value is `None`, and so refused where the value field admits no `None`. A word is matched as written, as
`Cut` matches one, so a padded word that only a `Padded()` cleaner strips is still a row of no value, where 7.x's
`PaddedCsv` dropped it.

`flatread.next` reads a sheet read long whose key columns sit under group headings, as 7.x's `GroupedSheet` does, by
`Cut(header_row=n, above=1)` and `shape=Long(keys=..., key_count=2, spacers=True)`: each column's header is its group's
heading over its label, joined by U+001F (a heading heads its own column and those to its right with none of their own),
and `keys` reads the group and the label from it. Three reads differ from 7.x's: every heading and label is read
stripped of its whitespace (EIA's ` East` reads `East`), where 7.x read each as written; a spacer, a key column with no
label, that holds a cell raises `ReadError`, naming its row, where 7.x dropped it unread; and `above=n`, for 7.x's
`_groups_row` *n* rows over the header, stacks every row in between into each column's header too, where 7.x read the
headings' row alone, so a `keys` that skips them reads such a sheet
(`re.compile(r"(?P<group>[^\x1f]+)\x1f[^\x1f]*\x1f(?P<label>[^\x1f]+)")`, for one row in between).

`flatread.next` reads one table of a file of several one after another, as 7.x's `SectionedCsv` does (EIA's WPSR
tables), with the `Sectioned(pattern, at=..., count=...)` table finder: a row opens a table where its raw text
fullmatches `pattern`, a `str` regex, where 7.x matched at its start; the grid opens with one and holds `count`; and
table `at` (from 0), its rows up to the next table's, is handed to `table` (`Header()` by default), as `Beside` and
`Given` hand theirs on. A grid of another count, or one opening otherwise, raises `UnknownLayoutError`; an `at` that is
no table of `count`, or a pattern compiled from bytes (as 7.x's `_section` may be), raises `LayoutError` when built. A
sheet's tables are found by their rows' raw text too, as `Titled` reads them. Three reads differ from 7.x's: a row keeps
its number in the file, where 7.x numbered a table's rows from its own header, so an error names the file's line; a line
inside a quoted cell is no row's start, so it opens no table, where 7.x matched it and so counted one table more; and a
body opening with a byte order mark is read, `Csv` dropping the mark first, where 7.x found no table at its first byte.

`flatread.next` reads the `Spilled` marker (`flatread.fields`), 7.x's `SpilledCsv` as a field's own: in a clean,
unquoted file whose one text field may write its separator (SEC's `BAM| ENTMT INC`), a row wider than the header holds
its surplus cells in the field marked `Spilled()`, the cells from the header's place of its label on joined back by the
separator. A row as wide as the header, or narrower, reads as any row does, and a header that lacks the label raises
`UnknownLayoutError`. The finder joins them, as it cuts a text table below its header line: `Header`, `Preamble`,
`Titled`, `Trailer`, `Noted`, and a `Given` or `Sectioned` over one each say so (`spills`), as a finder of one's own
that hands its grid to one of them may. Two spilled fields, one that is no `str`, a `Cell`'s or a `Numbered` one, one
a stage states, a format other than a `Csv` that quotes nothing (`quote=None`), or a finder that does not spill
(`Headerless`, `Cut`, `Found`, `Report`, `Beside`) raise `LayoutError` when the reader is built. In
`flatread.next.extend`, a `Lines` grid holds the `separator` its cells were split at, and a `ReadContext` the `spilled`
field. Two reads differ from 7.x's: a header in another order than the struct's reads under `Header(header=Named())`,
as any `flatread.next` header does, where 7.x's `CsvFile` read it by its labels; and a body holding every character
7.x carried the separator by while polars read it (U+001C to U+001F) is read, where 7.x refused it.

`flatread.next`'s public surface is smaller, what a reader declared for 0.5.0 changing so:

- A `Reader` has two public methods, `frame` and `rows`. `Reader.read` (the frame and the read's `ReadContext`) and
  the reader's parts (`row`, `format`, `table`, `shape`, `cells`, `source`, `empty`, `engine`) are private: keep a
  stage that two readers share as a value of its own. A reader shows itself as it was built (`repr`).
- `Numbered` is a field marker (above), not a shape: `shape=Numbered("row")` is `row: Annotated[int,
  Numbered(of="table")]` on the struct, and `shape=Numbered("row", start=0)` is `Numbered(of="table", start=0)`.
- `Reader(as_written=[...])` is gone; mark the field `AsWritten()` instead, now in `flatread.fields`, beside the other
  markers (it was `flatread.next.AsWritten`). The marker means both what each meant: a cell is its text exactly as the
  file writes it, none blanked or trimmed, and a sheet's number, boolean or moment cell is read as its text. So a
  field marked `AsWritten()` for a sheet's numbers alone now keeps a word for no value and a cell of spaces as their
  text: `Annotated[str | None, AsWritten()]` read with `null_values=["N/A"]` reads `"N/A"`, where 0.5.0 read `None`.
- The protocols and grids a stage of a format's own implements (`Source`, `Parser`, `TableFinder`, `HeaderRule`,
  `Shaper`, `Cleaner`, `Records`, `ReadContext`, `Lines`, `Cells`, `Table`, `Grid`, `Kind`, `Stream`, `HtmlRows`) are in
  `flatread.next.extend`, not `flatread.next`; `Engine` is no longer exported. The format and shape protocols,
  `flatread.next.Format` and `flatread.next.Shape` in 0.5.0, are `Parser` and `Shaper`: each name was a field marker's
  too (`flatread.fields.Format`, a date's format; `Shape`, a text field's regex). `flatread.next.Format` is now that
  date-format marker, so a stage that subclassed it subclasses `extend.Parser`. A reader whose stage is none of its
  kind (a marker as its format, a list as its shape) raises `LayoutError` when it is built, not on its first read.
  `extend.frame_and_context(reader, body)` returns a read's `ReadContext` beside its frame, for a stage built on
  another reader, as `Derived` is (a read in parts returns its last part's).
- A table finder takes no `stated` or `vouches` argument (`Header`, `Headerless`, `Noted`, `Preamble`, `Titled`,
  `Trailer`, `Cut`, `Found`, `Report`): each is the finder's own, and `Reader(empty=...)` says whether a table of no
  rows is an answer.

flatread has a native core, `flatread._native`, built from Rust (`Cargo.toml`, `rust/`) by maturin. Installing from git
now needs a Rust toolchain (1.88 or later). `flatread.next`'s `Csv` splits every body there, as `csv.reader` reads the
body's lines, where it tried four readings in polars and Python in turn. Cell for cell, it reads what it read
before (`tests/test_native.py` holds it to `csv` on generated bodies), and faster: a `Csv(misquoted=True)` read of
3 MB takes 11 ms, where it took 137 ms. The engine types a text table's plain fields (text, whole numbers, numbers,
booleans) there too, the columns over a thread a core, by the rules it typed them by in polars (`tests/test_native.py`
holds them to those expressions), so the CSV fast path that read through polars' parser is gone: the benchmark's 3 MB
CSV reads in 8.4 ms, where it read in 13.7 (7.x's `CsvFile` takes 9.9). Two bodies read otherwise:

- A body that is a byte order mark alone raises `EmptyBodyError`, where `Csv(misquoted=True)` let a plain
  `ValueError` escape.
- A cell longer than `csv`'s field limit (131,072 characters) is read under `Csv(misquoted=True)` too, as the other
  readings always read it, where that one refused it.

`flatread.next` reads a long table, a fixed-width file and an SDMX message faster, every cell as it read it. A
table of fewer plain columns than the machine has threads has them typed in pieces of 16,384 rows, a thread a core,
so a long table's few tall columns take every core, as a wide table's many do a column a thread. `Long` gathers each long column from the wide table, where it unpivoted
the table and then put its rows in record order. `Fixed` cuts its lines at their spans in the native core
(`tests/test_native.py` holds it to the polars expressions it replaces). `Sdmx` counts a series' observations in
libxml2, and `Observations` checks its rules in one pass. A long table whose header writes `_row` or `_key`,
the names its own columns took, or a key heading polars reads as a pattern (`*`, `^a$`), reads as any other, where
polars raised its own error or, read key by key, dropped that key's rows.

A date or time cell is read in the native core too, in `flatread.next` and in 7.x alike, where the core reads its
field's formats: `%Y`, `%y`, `%m`, `%d`, `%H`, `%M` and `%S` (the last five unpadded too, as `%-m` writes them), `%b`
and `%B`, beside literal text, and every period's (`%q` too). Each cell reads as it read in polars: polars' chrono took
each number greedily, then `strftime` refused a cell it writes otherwise, and a period is matched by its pattern
(`tests/test_native.py` holds the core to those polars expressions on generated formats and cells). A time in a zone,
any other directive and a leap second are read in polars, as before. A date field's cells are blanked in the same pass,
and a run of one cell, a long table's date on each of its keys' rows, is read once, so the engine no longer types such
a column's distinct cells and joins them back. Two cells read otherwise, in both APIs:

- A date of a year past 9999, which polars reads with its sign (`+10000-01-05`), is refused as no date, naming its
  cell, as one of the year 0 is, where `frame()` read it and `rows()` raised a bare `ValueError`: no date of Python's
  is in that year.
- A reader's words for no value may repeat one, or list `""`, where reading a text or date field raised polars' own
  `InvalidOperationError`.

On the benchmark's bodies (`benchmarks/test_speed.py`, best of 15 on an M2 Pro), a long table reads in 3.6 ms where it
read in 7.9 (7.x's `LongFile`, its dates read in the core too, takes 6.1), a fixed-width file in 2.8 ms where 4.5 (7.x's
3.9), the 3 MB CSV in 7.2 ms where 7.7, and an SDMX message in 32.1 ms where 34.9 (7.x's 32.2).

`flatread.next` takes each column by its label as written. A field labeled `*`, `^a$` or `^.*$`, which polars
reads as every column or as a pattern, and a keyed report's field named `_number`, which its rows' numbers were
named, read as any other, where each raised an error of polars' own or refused the report's header.

`flatread.next` no longer imports a 7.x reader's module. What both build on (a field's column and its cells'
typing, a zip's safe reading, and the safe loading of HTML, XML, SDMX, PDF and workbooks) moved to private modules
beside them, and an import contract in `pyproject.toml` holds `flatread.next` to them. `flatread.next.extend` exports
`Column`, what a header rule, a shaper and a cleaner are handed, and `PdfLine`, a records stage's lines, which a stage
of one's own imported from `flatread.core` and `flatread.pdf`. Nothing reads differently.

`flatread.next` refuses what 7.x refused, where it let it pass, and reads one file 7.x read:

- A stage or a marker whose setting its annotation does not admit (`Csv(closing="never")`, `Zip(bare="yes")`,
  `Numbered(of="sheet")`, `Label(1)`) raises `LayoutError` when the reader is built, naming the setting and what it
  takes, as 7.x's switches did; a stage a setting holds (a `Given`'s table) is checked too.
- A table finder stating a field the row lacks (a trailer's or a title's group, a `Given` value) raises `LayoutError`
  when the reader is built, and a `Given` value that is no text when it is built.
- A trailer's or a title's count that is no number of rows (`1,000`, a group that takes no part) is a `ReadError`,
  where Python's `ValueError` or `TypeError` escaped.
- A keyed report's row of no keys and no values is one row of empty cells, which its fields refuse as a `ReadError`,
  where polars' `ShapeError` escaped.
- An `.xlsx` date cell on Excel's day 60, 1900-02-29, which no calendar has, is refused wherever its sheet holds it, as
  a BIFF3 or BIFF4 one is; fastexcel reads it as 1900-02-28, and `next` did.
- A fixed-width part of a zip read part by part (`Zip(every=True)`) reads the field its name states, which takes no
  `Span`, where `Fixed` refused it; a name's group of a field that has a `Span` raises `LayoutError` when built.

`flatread.next` reads a CSV's cells as 7.x's `CsvFile` reads them, where it read them as a text table's:

- A number cell padded with whitespace (` 5`, `5 `) is refused, naming its cell and row, where it was trimmed;
  a `Padded()` cleaner reads it, as 7.x's `PaddedCsv` did. A text cell of spaces is that text, not no value. Both the
  typed fast path and the grid read this way, where polars' parser took ` 5` as 5: an unquoted body where a cell may
  open with a space or a tab is read as text and its numbers cast, and a quoted body's row check gives way to the grid
  on such a cell. That check's pattern is larger, so a quoted CSV of about 1,000 columns or more (was about 3,000) is
  read by the grid.
- A float cell that underflows (`1e-400`, which polars reads as `0.0`) is refused in every format, where the fast
  path and the grid read `0.0`.
- A body opening with two byte order marks raises `EncodingError`, where polars dropped the second too.
- `Csv(closing="always" | "sometimes")` reads a separator closing every line, or some, as 7.x's `_closing_separator`
  did; a line without it under `"always"` raises `RaggedRowError`, naming the line. `Headers(blank=[""])` stood in for
  it, and took a blank column anywhere in the header.

A `flatread.next` sheet's date-and-time or time field may name no `Format`, as a 7.x `SheetFile`'s may: it reads the
sheet's date cells alone, and refuses a text cell, naming it. A text format's such field still needs its `Format`.
A sheet's number cell is read as 7.x reads it in two more places: under a date field with a `Format` of its own, its
digits are text in that format (`198803` for `%Y%m`), and one that is a word for none (a stored `NaN` under
`null_values=["NaN"]`) holds none, where both were refused.

A sheet that writes its numbers as text as well as in number cells reads with each number field marked
`NumberText()`, as 7.x's `TextNumbersSheet` read it: a number field's text cell is its text's number, strictly (an
int's digits after an optional `-`, of 64 bits, digit for digit; a float's a plain decimal, no exponent, `nan` or
`inf`), and any other text refused, naming it. With `cells=[Padded()]` it reads what 7.x's `PaddedSheet` and
`TextNumbersSheet` read together.

`Noted(header_row=..., ends="bare" | "undated")` finds a table with notes under it, as 7.x's `NotedSheet` and
`DatedSheet` do: its rows end at the first holding nothing past its first column, or at the first whose first cell is
no date cell (a sheet's alone), and a cell past the first column among the notes below raises, naming its row.

`Header(header_row=...)` drops the rows above a header row unread, as 7.x's `header_row` does. `Beside(at=..., table=...)` reads a sheet's table with more beside it, as 7.x's `BesideSheet` does: only the table's
columns are kept (the first, one a field, or those `at` names), and `table` finds the table in them, so
`Beside(table=Noted())` reads a table with notes under it and more beside it.

`Headerless(fields=...)` reads a file of rows with no header, each row's cells the fields' columns in order;
`Given(values, table=...)` states fields the reader knows for every row of a file (the table it is of); and a field
marked `Numbered` (below) is each row's number, which no cell holds.

`Long(by_key=True)` writes a long table key by key, a series' rows together, as 7.x's `_by_key` does; and
`Preamble()`'s header opens with the first column no stage states, so it composes with `Given`.

In the `flatread` readers: `TitledCsv` refuses a blank line below its titles, where polars skipped it before the header.
In both, a body of CRLF lines that ends in a CR alone raises `TruncatedFileError`: it was cut between the CR and the
LF, and `final_line_ending=True` took the CR for a whole line ending.

`flatread.next`'s `Reader(cells=...)` takes one cleaner or a sequence of them, in order: `cells=Padded()` is
`cells=[Padded()]`. A set or a mapping, which has no order, or an item that is no cleaner raises `LayoutError` when
the reader is built; `cells=None`, as `shape=None`, is none.

`flatread.next` exports the field markers beside its stages (`Label`, `Format`, `AsWritten`, `Flag`, `Joined`, `Span`,
`Cell`, `Link`, `NonFinite`, `NumberText`, `Carried`, `Numbered`), so one import builds a reader: `fr.Label("Date")`.
They are the `flatread.fields` classes themselves, which 7.x keeps importing. `Shape` is not exported: a text field's
pattern is msgspec's own `Meta(pattern=...)`, which every `flatread.next` read checks (a CSV's, a sheet's one-load read
too). It is searched, as msgspec searches it, so `Shape(r"X")` is `Meta(pattern=r"^(?:X)$")`, and read as Python's `re`
reads it, as msgspec reads it, where 7.x's `Shape` was read by polars' engine, which raised its own `ComputeError` on
every read of a pattern it cannot compile. `next` still reads a `Shape` on a struct 7.x shares. A cell a pattern refuses
is now "not a match for '...'", not "not matching '...'".

`flatread.next`'s `Sheet` read a header below the sheet's first row, `Header(header_row=n)`, through its one-load
read whenever the sheet's first row also wrote the struct's labels, so the rows above the header were read as data:
a sheet repeating its header on row 1 and row 3 read row 2 and row 3's header as rows. It reads such a header through
its grid, from row *n*, as it always meant to. The one-load read also skipped the sheet's leading empty rows, as
fastexcel does by default, so it took a header under empty rows for row 1's and numbered its rows from 2, where the
grid refuses it; it now reads the sheet from its first row, as the grid does.

`flatread.next`'s `Given`, `Beside` and `Sectioned` show the reader their own finder's header rule and whether it
finds a column by its label. A reader of a `Label` with alternatives under `Given(table=Header(header=Named()))`, or
over a `Found`, was refused when built as though no header read by name; the rule's own check (`Named(required=...)`)
now runs when the reader is built, and a rule beside a shape is refused through them as it is without them.

`flatread.next`'s `Sdmx` reads a data set's series, a row each, with `rows="series"`, as 7.x's `SdmxSeries` does
(`rows="observations"`, the default, reads a row per observation, as before). The row's first field is the series'
key and the others its attributes, but for a field marked `Annotation(type)`, a new marker in `flatread.fields`: the
text of the series' annotation of that type, 7.x's `_described` as a field's own (`short_description: Annotated[str,
Annotation("Short Description")]`). Each series carries exactly the struct's attributes, and exactly its annotations
in the struct's order, and its key is unique within its data set, each refused in 7.x's words; the message is checked
and streamed as the observations are. An `Annotation` under any other format or under `Sdmx`'s observations, one on
the key or on a `Numbered` field, and `rows` of neither kind raise `LayoutError` when the reader is built. A field's
`Column` (`flatread.core`) carries its `annotation`. An annotation is SDMX-ML 1.0's `common:Annotation`, as 7.x's
defaults named it: its element names are no longer a format's to set. Three reads differ from 7.x's: the annotations
are read in the struct's order, where 7.x's `_described` set the order and paired its texts with the struct's fields
in theirs, so a mapping in another order read each text into another field; a series of a struct that names no
annotation may write no annotations element, which 7.x required; and an empty attribute or annotation text is an
empty cell, refused unless the field admits `None` (or keeps its text, `AsWritten()`), where 7.x read `""`.

7.x's `SheetFile._value`, a sheet cell's value hook, is not ported to `flatread.next`: a `Cleaner` of one's own
(`cells=`), which sees each column's text and its `Column`, with `NumberText()` for a number field whose cells may be
text, reads what it read (a close and its change in one cell, `13.25 (+0.75)`, as its first number; a known erratum
in a first cell as no value, refused once it is gone; a text column's `2026-01-02 00:00:00` as `2026-01-02`; dates
written as text, ` 01/13/2026 `, beside starred figures, `1,234*`). A date cell in a text field is read only
`AsWritten()`, as its text (`2026-01-02 00:00:00`), which no cleaner rewrites: a `Derived` reader rewrites the frame
of one that reads it so (`2026-01-02`), and its `rows()` are the struct's.

`flatread.next`'s `Spilled` field's column is found as the header rule finds it, by its label or an alternative, each
heading folded by the rule's `heading`, and only where a line is wider than the header: a header its rule reads
without the column, or under another of its words, was refused on every read. A finder of one's own whose grid holds
no separator raises `LayoutError` on a wide line, where it failed an assertion. A field a stage states for every row
(a finder's group, a given value, a part's name's) is none of `ReadContext.columns`, so a format that lays its cells
out by the struct (`XmlRecords`) lays out none for it: such a reader built, then refused every read.

`flatread.next`'s `NonFinite` of words refuses a cell of spaces alone, as 7.x's `SdmxCsv` refused an `OBS_VALUE` of
them, where it read no value: a file that names its words writes each number exactly, unless a cleaner empties the
cell (`Padded()`). A `Flag`'s or a `NonFinite`'s word that is one of the reader's `null_values` raises `LayoutError`
when the reader is built, where each such cell read as no value. A shape may check the struct when the reader is
built, as a format may: `Observations` over a struct with no column of its period, value or status (an `Sdmx`'s
series) raises `LayoutError` then, where every read raised polars' `ColumnNotFoundError`.

`flatread.next.stream_zip(chunks, member=...)` reads one member of a zip too large to hold as its async download
arrives, as 7.x's `StreamedZip` does, its switches `_alone` and `_nested` as `alone=` and `nested=`: an async iterator
of the member's bytes as they inflate, a MiB at most a step, the member's CRC-32 and size checked once it ends, the rest
of the zip never fetched. It is a function beside the reader, not a source, as a reader's finders need the whole table:
a caller joins the bytes for a reader of the member alone, or cuts them into blocks of whole lines and reads each. A
*member* is a `str`, the member's whole name, or a compiled pattern of `str`, where a `str` raised `AttributeError`
reading a zip; any other raises `LayoutError` at the call, and `Zip`'s when the stage is built: a bytes pattern raised
`TypeError` reading a zip, and a `bare` one read a body that is no zip, so such a reader that read only bare bodies is
now refused when built.

The forward read that `stream_zip` and 7.x's `StreamedZip` share changed in four ways:

- **It reads more.** A zip64 member is read by its zip64 record's sizes, or its descriptor's 8-byte ones, where it was
  refused. A member past 4 GiB as java.util.zip writes one, its descriptor's sizes 8 bytes with no zip64 record, is
  read, where it was read whole and then called damaged: a descriptor is read as the layout, of either width, signed
  or not, that states the sizes the member's data has, and of two, the one a zip record follows. A member with a
  descriptor whose header states its sizes too (Info-ZIP's streamed members) is read by them, where a stored one was
  refused, and one before the one read is passed by them, an encrypted one too, as one without a descriptor was. A
  member before the one read compressed by another method is passed by its size, where it was refused. With
  `nested`, every zip stored in the zip is looked through in turn, and the zip's own members too, where only the first
  stored zip was: a `.ZIP` as well as a `.zip`, and one Info-ZIP streams, its size beside its descriptor. A `.zip`
  member that opens as no zip, is encrypted, or is empty, is passed as any other member. A member's name and sizes
  are read as `zipfile` reads them: by Info-ZIP's Unicode Path record (one that is no UTF-8 raising `EncodingError`,
  as `zipfile` refuses it), and to a NUL, where the name was the header's bytes alone, and by a zip64 record only where the header's size is `0xFFFFFFFF`, so a zip copied from one past
  4 GiB, which keeps the record beside its real sizes, reads, where it was refused as zip64. A deflated member of no
  data is empty, where it would not inflate; a member whose header states its sizes beside a descriptor's flag is
  read by them where no descriptor follows; and a mark a zip written to be split opens with is passed, where the zip
  was no zip.
- **It refuses what it accepted.** A member must be followed by the next member's local header or the central
  directory, or the sizes its header states are not its own: a stored member whose header stated sizes of 0 read as
  empty, and now raises `CorruptArchiveError`, as does an end record right after the member, which `alone` called a
  second member (`UnknownLayoutError`), and a zip that ends right after the member raises `TruncatedFileError`, where
  without `alone` it was read. A deflated member's data is read no further than its header states, beside a
  descriptor too, where a stream that never ended was read without end. Sizes of `0xFFFFFFFF` in a header with no
  zip64 record raise `CorruptArchiveError`, where the member was refused as zip64 (`ReadError`), as does a stored
  member whose header states two sizes, where its data's size was taken, so a stored zip before the member whose data
  size was zeroed no longer passes for the next member and its own. The member read with
  a descriptor is checked against its data's size there too, as a stored zip under `nested` is against both sizes its
  header states, where its data's alone was. A stored member whose size only its descriptor states is refused, an
  empty one too, where it was "compressed by method 0": read forward, data that opens as an empty member's descriptor
  would could pass for one, and a member planted after it be read in another's place. An encrypted member is refused
  as encrypted (`ReadError`), before its method is looked at, where it would not inflate (`CorruptArchiveError`): one
  flagged encrypted over data in the clear, which was read, too. A member before the one read whose header
  central-directory encryption masks is refused as encrypted.
- **It names what it refused.** A member before the one read whose header states other sizes than its own raises
  `CorruptArchiveError`, where the zip was said to hold no member matching (`UnknownLayoutError`), and one whose
  descriptor states another data size, so too; damage within its data that leaves its size its own does not matter,
  as before, as it is not read. A zip of no member, its end record alone, zip64's too, holds no member matching
  (`UnknownLayoutError`), as `Zip` says, where it was no zip (`CorruptArchiveError`). A zip stored in the zip cut short
  is damaged (`CorruptArchiveError`), not a download cut. A deflated member that will not inflate is named, and an
  error of one member names it as `ReadError.member` too, a header cut inside its extra field included.
- **It yields in even steps.** A stored member is yielded a MiB at most a step, as a deflated one is, however large
  its chunks. A giant chunk is inflated a MiB of its data at a time, where its rest was copied at every step, and
  many small members in one chunk read in time linear in it, where each member's descriptor moved the rest of it. A
  member whose last step filled its MiB while zlib held more yields its last bytes at once, where it waited for the
  next chunk. The read stops once the signature of the record after the member has arrived, after its descriptor
  where it has one: where the member ends a chunk, that is one chunk more than 7.x fetched without `alone`.

As before, the first member matching is the one read: a forward read stops at it and never sees a later one, which
`alone` refuses; and of a zip set before another one, in one body, the first is read, where `zipfile` reads the last. The read takes a member's local header at its word where the next member's local header or the
central directory follows the member: damage that leaves a header consistent goes unseen, as where a stored member's
CRC-32 and sizes are all zeroed and its data is itself a zip, whose first record then passes for the next member's;
`alone` refuses that too, where the data opens with a local header. A deflated member whose header overstates its data's size reads as before, its data ending
where its stream does where one of those records follows the stream.

## 0.5.0

Numbering restarts at 0.5.0. Releases 1.0.0 through 7.2.0 came out within one week while the API was still being
found, so their numbers record that search, not stability. flatread stays at 0.x until its API holds still, and any
0.x minor may change it. A version resolver orders 7.2.0 above 0.5.0, so pin a tag (`@v0.5.0`), not a range.
The tags v1.0.0 through v7.2.0 stay as they are.

The `flatread` readers read every file as 7.2.0 does but two, each below: a sheet's `int` field refuses a number cell
at or past 2\*\*53, and a workbook whose zip lists a name twice is refused. New:

- `flatread.next`, a preview: a reader is `Reader(Row, format, table=..., shape=..., cells=[...], source=...)`, a
  pipeline of frozen stage values instead of a class per quirk (README, "flatread.next (preview)"). Its formats are
  `Csv`, `Sheet`, `Layout` (fixed width), `Pdf` and `Sdmx`, and its stages are `Header`, `Titled`, `Trailer`, `Long`,
  `Observations`, `Derived`, `Padded` and `Zip`. One engine types every format's cells, and a reader checks msgspec
  `Meta` constraints itself.
- `flatread.next` numbers a row as its file does (a text file's line, a sheet's row), not from the first data row.
- Its fast paths: a CSV whose fields are all plain text, numbers or booleans is typed by polars directly, its rows
  counted by one regex over the body and checked against what polars read; a sheet of such fields loads once. Either
  path gives way to the general one on anything it cannot vouch for, so both read every body the general path does.
- A whole number past 64 bits in an int field is refused as a `ReadError`, where the general path raised polars'
  `InvalidOperationError`.

Also in 0.5.0:

- `flatread.next` reads a header that is not the struct's labels in order: every table finder (`Header`, `Preamble`,
  `Titled`, `Trailer`) takes a `header=` rule. `Headers(lacking=...)` reads a file published under several headers,
  each the struct's labels in order with some left out, as `HeadersCsv` does; `Named(...)` one whose header names its
  columns in any order, as `NamedCsv` does, with `Label` alternatives, a `heading` that folds each cell, and fields
  `required` in every header. Both drop `unread` columns and check that `blank` ones hold nothing, which next lacked.
  A format whose headers follow a rule of their own implements `HeaderRule`.
- `flatread.next` cuts a table from an irregular grid, as `CsvText`, `SheetText` and `GridFile`'s pieces do:
  `Cut(header_row=..., above=..., title=..., filled=..., ends="blank", band=..., full_rows=...)`, one finder for a CSV
  and a sheet, which keeps a sheet's cell kinds. `Csv(misquoted=True)` reads a stray quote as text, as `CsvText`'s
  `_misquoted` does, and `Long` reads the record columns of a header over several rows by their last line.
- `flatread.next`'s `Long` takes `LongFile`'s switches: `key_count` (a header naming several keys, each from its
  group), `spacers`, `scattered` and `beside` record columns, `repeats` and `needs_rows`. A sheet's key is its header
  text typed as the key field, as `LongFile` types it; next refused an `int` key on a sheet before.
- `flatread.next` finds an export's header by its key field's words, as `FoundTable` (`FoundCsv`, `FoundSheet`) does:
  `Found(key=..., heading=..., open=..., section=..., section_field=..., numbered_rows=...)`. A finder or header rule
  that reads by name sets `by_name`, and only then may a `Label` name alternatives.
- `flatread.next` reads a report laid out for a page, as `ReportFile` and `KeyedReport` do: the `Text` format reads a
  file of lines, the `Report` finder its rows among header and framing lines (a format checks more by subclassing it
  and overriding `check`), and the `Keyed` shape a report's runs of values long, a row per key.
- `flatread.next` reads a label two fields share by place, as 7.x does (a header that writes `%` twice); a header
  read by name refuses one, which it cannot tell apart.
- `flatread.next` reads HTML pages, as `HtmlFile` and `HtmlRecords` do: the `Html` format reads a page's one table
  (`table=` its selector), and `HtmlRecords` records that are elements (`record=`, under `heading=` headings matching
  `heading_pattern`). Each cell is read by its field: a `Link` field's as its link's `href`, a field that is no text's
  as one text run, and fields sharing a cell each their own way. A format of its own subclasses either, overriding
  `tables`, `rows` (returning `HtmlRows`), `records`, `is_record` or `value`. A header cell no field reads is text,
  for a header rule to drop, or, with `unread_cells="value"`, one text run, for `Long` to type.
- **A sheet's number cell in an `int` field must hold a whole number below 2\*\*53**, and one at or past it raises
  `ReadError`. A number cell is a double, so `9007199254740993` written in a workbook loaded as `9007199254740992`
  and read with no error; 7.2.0 read every whole double up to 2\*\*63. Excel holds 15 digits, so no workbook
  Excel writes holds such a number; a reader of one that does must read the column as text: a `str` field, marked
  `AsWritten()` in `flatread.next`. This holds for `SheetFile`, the sheet readers built on it, and `flatread.next`'s `Sheet`.
- `flatread.next` gains three stages the class-per-quirk readers had: `Thousands()`, a cleaner for numbers grouped in
  thousands (`ThousandsCsv`, `Thousands`); `Zip(member, bare=True)`, a file published zipped or bare
  (`ZippedOrBare`); and `Transcoded(encodings, eof=, lossy=, source=)`, a file in a legacy encoding, the body or a
  zip's member (`Transcoded`).
- `flatread.next` gains `Preamble(label=None)`, a table finder for a header below a preamble of any length, one stage
  for a CSV and a sheet (`PreambleCsv`, `PreambleSheet`). A CSV's blank first line is now the table finder's to
  refuse, not `Csv`'s, so a preamble may open with one; `Header()` refuses it as before.
- `flatread.next` reads no sheet number cell into a `str` field unless the field is marked `AsWritten()`: a ZIP code
  or CUSIP stored as a number has lost its leading zeros, so it is refused, not read as `2134`. `SheetFile` still
  reads such a cell as its number's text (design-review finding 1, left to 7.x as it is).
- `flatread.next`'s `Csv` reads a cell holding a vertical tab, a form feed, a line or paragraph separator, or a lone CR
  as one cell, as polars and `CsvFile` do. Before, it broke the row there and raised `RaggedRowError`.
- The README states the versioning policy (a "Versions" section): what a 0.x patch and minor release may change, and
  what 1.0.0 waits for.
- Property tests (`tests/test_properties.py`, hypothesis) read generated tables back exactly, and damaged ones and
  bytes of no format as rows or a `ReadError`, through the CSV, sheet, XML and HTML readers of both APIs, and hold
  the two CSV readers to the same rows. They found the two defects above.
- A workbook whose zip lists a member's name twice raises `CorruptArchiveError`, as every other zip a reader opens
  does. Before, a sheet reader opened it.
- Importing `flatread.pdf` no longer changes pdfminer for any other caller: outside a flatread read, its stream decoders
  are pdfminer's own again, logging included. The caps and the linear-time `decompress_corrupted` apply only during a
  flatread read.
- A `ReadError` carries `row`, `label` and `member` as attributes beside its message, each `None` where not known. A
  `flatread.next` reader sets all three wherever its message names them, numbering a row as its file does; the other
  readers set `row` and `label` on a cell's error, numbering rows as their messages do.
- A `LayoutError` raised inside a read now stays a `LayoutError` at the five places that turn a `ValueError` into a
  `ReadError` naming where. No read is known to reach them with one, so no reader is known to read differently.
- One test of a Rust panic (`flatread.core._panicked`) serves every reader. Before, the core, sheet and
  `flatread.next` readers each had their own.

## 7.2.0

7.2 refuses, when a reader is built, declarations 7.1 read without a word, each reading a file otherwise than it
says. A reader 7.1 built may raise `LayoutError` now; none of these read its file as declared:

- A switch within two edits of one its pieces read (`_quotechar` for `_quote_char`), which 7.1 ignored. A format that
  keeps a value of its own under such a name annotates it in its class (`_header_alone: ClassVar[bool] = True`).
- A switch annotated as a boolean, a number, text or `Literal` values, set to none of them (`_closing_separator =
  "never"`, read as `None`; `_header = "no"`, a `TypeError` once read).
- A `CsvFile` separator or `_quote_char` that is not one character of one byte, ends a line, or is the other; a
  `CsvText` separator of more than one character.
- A field whose type names a msgspec `Meta` constraint (`ge`, `max_length`, `pattern`, `tz` and the rest), which
  `rows()` never checked: state a pattern as a `Shape`, values as a `Literal`. A `Meta` of descriptions alone is kept.
- A keyword-only struct (`kw_only=True`), whose `rows()` raised `TypeError`; a `Flag` whose two words are one, every
  cell read as false; a `_given` value not of its field's type (`3.7` for an `int`, read as `3`).

Three faults now raise the kind they are, each still a `ReadError`: an XML or SDMX body cut short is a
`TruncatedFileError`, XML bytes its encoding does not read an `EncodingError`, and a fixed-width line of another width
a `RaggedRowError`. Their messages are 7.1's.

## 7.1.0

7.1 adds five kinds of `ReadError`: `TruncatedFileError`, `ControlTotalError`, `UnknownLayoutError`,
`CorruptArchiveError` and `EncodingError`. Each is a `ReadError`, so code that catches one catches them, and the
messages are 7.0's. A `FoundCsv` cell past `csv`'s field size limit is a `ReadError`, where 7.0 let `csv.Error` out.

## 7.0.0

A reader declared for 6.0 reads the same files the same way, but for these:

- `HeadersCsv`, `NamedCsv`, `TrailerCsv`, `SpilledCsv` and `TitledCsv` have no constructor of their own: each takes
  `CsvFile`'s keywords, as before, and checks its switches in `File._check_switches()`. A misdeclared one raises the
  same `LayoutError` when built; where it has two faults, which one is named first may differ.
- A `NamedCsv`'s empty or mistyped cell is named by the header's label, as every other reader names it, not by its
  field.
- Blank handling is one switch per reader, in one vocabulary: `SheetFile._gaps = True` → `_blank_rows = "drop"`,
  `SheetFile._blank_rows = True` → `_blank_rows = "keep"` (the default is `"refuse"`); `ReportFile._skip_blank =
  False` → `_blank_lines = "read"` (the default is `"drop"`); `LongFile._empty_rows = False` → `_empty_cells = "drop"`
  (the default is `"keep"`); `LongFile._spacers` → `_spacer_columns`. An old name, or a value none of these, is a
  `LayoutError` when built, so a format not yet moved is not read otherwise.
- A `TitledSheet` title with a group (`count`, or one named for a field) is a `LayoutError` when built: a sheet's title
  states no field and counts no rows, which it ignored before. A `TitledSheet` with no `_titles` is one too.
- Seven readers and switches have plain names: `SheetsFile` → `EverySheet`, `CellHeaderSheet` →
  `TypedHeaderSheet`, `NumberTextSheet` → `TextNumbersSheet`, `OnlySheet` → `OneSheet`, `LongReport` → `KeyedReport`
  (it is no `LongFile`), `FoundTable._row_count` → `_numbered_rows`, `LongFile._bare_header_refused` →
  `_header_needs_rows`. The old names are gone.
- A name is a method on every piece that has it, or a value on every piece that has it, since pieces that compose
  share one class (`tests/test_switch_names.py` checks): `FixedWidthFile._stated` → `_outside_fields` (the fields
  the lines above or below its table state), `SdmxObservations._value` → `_value_label` (the observation's value
  attribute). The other six such names were internal. A switch set under its 6.0 name is a `LayoutError` when built.

## 6.0.0

6.0 makes 5.0's readers one public API. A reader declared for 5.0 reads the same files the same way, but for these:

- Every body error is a `ReadError`, every declaration error a `LayoutError`; `UnknownLayoutError` is gone.
- A CSV's boolean column is `true` or `false` exactly, as in every other reader (polars read `TRUE` and `tRuE` too).
- A CSV's mistyped cell, Flag or date error names the header's label and the row, not polars' message or the field.
- `GridFile`, `TitledGrid`, `FilledHeader`, `BlankEnded` and `BesideGrid` moved from `flatread.core` to
  `flatread.grids`, and `FoundSheet` from `flatread.found` to `flatread.sheets` (so `flatread.found` needs no extra).
- `HeadersCsv._headers`, each header's labels written out again, is `_headers_lacking`: each published header by the
  fields it lacks (`((), ("shares",))`), so a label is written once, in the struct. A lacked field must admit `None`.
- `NamedCsv._carried` is gone: a header must name the column of every field that holds a value on every row, which
  the struct says; `_required_fields` names any other field whose column every header names.
- The pieces compose in any order where they can (`HeadersCsv` before or after `PaddedCsv` or `TitledCsv`), and an
  order that cannot read is a `LayoutError` when built: list `LongFile` before `Carried`, and every piece before the
  CSV or fixed-width reader that ends the read. A field a trailer, title or zip member's name states is stated to
  every piece (`File._stated_fields()`), so `ZippedFiles` composes with `HeadersCsv`, `NamedCsv` and `LongFile`.
- A switch is checked when the reader is built (`File._check_switches()`): one left unset, a regex group naming no
  field, a `Shape` polars cannot compile, an unknown zone, a `Format` that writes what its field cannot hold, `%z`.
  A constructor that sets a switch (`_keys`, `_member`) sets it before calling `super().__init__()`.
- Stricter reads: an HTML number, date or boolean cell is one text run (`5.3<sup>1</sup>` raises, not `5.31`); a cut
  HTML page, a page's bytes that are not its declared charset, a title or trailer that is not UTF-8, and a `FoundCsv`
  line narrower than its header raise; a sheet's text cell in a number or boolean field raises; `%y` reads 69 as
  1969, as `strptime` does; `PaddedCsv` strips a cell before matching its tokens; `SectionedCsv` matches where a
  line begins; an SDMX-CSV's floats are finite but `obs_value`'s (`File._non_finite`).
- An error names the file's own row in every grid reader, and the header's label, not the field.
- `null_values=` is every text reader's constructor argument (XML, HTML, PDF, report, found, fixed-width).
- `SdmxData._member` is `_zipped_member` (it streams the member; `ZippedFile` composes too). `row_one` left
  `File.__init__`. The hooks' column, `flatread.core.Column`, is public.
- Renamed switches: `ReportFile._header` → `_header_lines`,
  `ReportFile._end` → `_last_line`; `LongReport._key` → `_key_field`; `HtmlFile._table` → `_table_selector`;
  `HtmlRecords._record`, `_heading`, `_stated` → `_record_selector`, `_heading_selector`, `_heading_pattern`;
  `FoundTable._section`, `_stated` → `_section_prefix`, `_section_field`; `FoundTable._nulls` → the `null_values=`
  constructor argument.
- `scalar_type`, `check_ending`, `text_sheet` and `SheetFile.frame_on` are private.
