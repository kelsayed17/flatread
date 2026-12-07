//! Delimited text, split as Python's `csv.reader` splits the body's lines split at LF.
//!
//! The state machine is `CPython`'s `Modules/_csv.c` (`parse_process_char`) for `QUOTE_MINIMAL` or `QUOTE_NONE`,
//! `doublequote`, no escape character and no `skipinitialspace`, with one difference flatread has always made: a CR
//! that ends no CRLF is a cell's text, as polars reads it, where `csv` would refuse it. A file whose lines close with
//! a separator past their last cell ([`Closing`]) has that separator's empty cell dropped as each row is split, never
//! inside a quoted cell. `tests/test_native.py` holds it to `csv` itself.
//!
//! A body of 1 MiB or more is cut in pieces, a thread a core, each after a LF and split as though a row starts there.
//! The state after a LF is a row's start unless the LF is a quoted cell's text, and quote parity cannot tell the two
//! apart beforehand: a quote inside an unquoted cell is its text (`a"b,"c` LF `d"` is two cells, its LF quoted, after
//! two quotes). So each cut is checked once its pieces are split: a piece whose last row ran on past its end inside a
//! quoted cell has that row split again, on, until a row ends where the next pieces' split starts one. From a row's
//! start the split is the body's own (the state is the row's start, the lines counted alike), so the rows of each
//! piece from there on are the body's, as split whole.

use std::sync::Arc;

use arrow_array::builder::make_view;
use arrow_array::{Array, ArrayRef, Int64Array, RecordBatch, StringViewArray, new_null_array};
use arrow_buffer::{Buffer, NullBufferBuilder, ScalarBuffer};
use arrow_schema::{DataType, Field, Schema, SchemaRef};

/// Why a body is no delimited text, at the row whose first line is *row* (from 1).
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Refusal {
    /// A character after a quoted cell's closing quote other than the separator or a line end (strict only).
    Expected { row: i64 },
    /// The body ends inside a quoted cell (strict only).
    Cut { row: i64 },
    /// A row that does not end with its closing separator, or a quoted cell spanning its lines ([`Closing::Always`]).
    Unclosed { row: i64 },
    /// A row so wide that the grid, its rows padded to it, would pass the body's [`bound`].
    Wide { row: i64 },
}

impl Refusal {
    /// The refusal of the row *lines* lines on: a piece's, which numbers its lines from its own first.
    fn after(self, lines: i64) -> Self {
        match self {
            Self::Expected { row } => Self::Expected { row: row + lines },
            Self::Cut { row } => Self::Cut { row: row + lines },
            Self::Unclosed { row } => Self::Unclosed { row: row + lines },
            Self::Wide { row } => Self::Wide { row: row + lines },
        }
    }
}

/// The cells a body is split into at most for each of its bytes ([`bound`]).
pub const CELLS_A_BYTE: usize = 4;

/// The cells a body is split into at most however few its bytes, 2^20: a body under 256 KiB's ([`bound`]).
pub const FEWEST_CELLS: usize = 1 << 20;

/// The most cells a body of *bytes* bytes is split into, its rows padded to the widest and each column counted as
/// [`COLUMN`] more: [`CELLS_A_BYTE`] a byte, and [`FEWEST_CELLS`] for a smaller body. Rows as wide as each other hold at
/// most a cell a byte (and one), each cell the separator's or the line break's; ragged ones pad past it, as a header,
/// a row of *n* commas and *n* short rows hold n² cells in 3n bytes.
pub fn bound(bytes: usize) -> usize {
    bytes.saturating_mul(CELLS_A_BYTE).max(FEWEST_CELLS)
}

/// The bytes of text a workbook's sheets hold at most for each of its bytes ([`text_bound`]): 79 times the most of 30
/// workbooks measured, 3.2 (a publisher's; sheets of 2,000 to 16,384 numeric columns 2.0), and twice a sheet's that
/// repeats one note of 1,000 characters on each of 50,000 rows (118).
pub const TEXT_A_BYTE: usize = 256;

/// The bytes of text a workbook's sheets hold at most however few its bytes, 16 MiB: a workbook under 64 KiB's.
pub const FEWEST_TEXT: usize = 1 << 24;

/// The most bytes of text the sheets read of a workbook of *bytes* bytes hold, each cell's counted twice (its column's
/// and its row's raw text): [`TEXT_A_BYTE`] a byte, and [`FEWEST_TEXT`] for a smaller workbook. A shared string, held
/// once, is the text of every cell naming it: a 105 KB workbook naming one of 10,000 characters 20,000 times took 384
/// MiB.
pub fn text_bound(bytes: usize) -> usize {
    bytes.saturating_mul(TEXT_A_BYTE).max(FEWEST_TEXT)
}

/// What a read spends on a column beside its cells, in cells of 16 bytes, a view's: the splitter's builders some 500
/// bytes, polars' frame some 2,200 more, and a header's finding and typing the rest of the 6 to 9 KB measured.
pub const COLUMN: usize = 512;

/// What a read under `Cut` spends on a column beside its cells, in the same cells: some 22 KB, 2.75 times a read's
/// under `Header`. The splitter knows no finder, so `Cut` holds its grid to [`bound`] with each column counted so.
pub const CUT_COLUMN: usize = 1408;

/// What a read under `Noted` spends on a column beside its cells, in the same cells: some 20 KB, its two passes over
/// every column for the table's end and its notes on top of a header's read. `Noted` holds its grid as `Cut` does.
pub const NOTED_COLUMN: usize = 1280;

/// What a read spends on a sheet's filled column beside its cells, in the same cells: some 10.8 KB, its grid some 4 of
/// them (the native reader's cells, one Arrow column the four frames' columns are slices of, and the rows' text), the
/// header's finding and a long table's stacking the rest. The sheet reader holds a sheet's span to [`bound`] of the
/// workbook's bytes with each column counted so.
pub const SHEET_COLUMN: usize = 704;

/// A separator closing a file's lines, past their last cell.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Closing {
    /// None: a separator before a line's end opens an empty last cell.
    Never,
    /// Every line's, the header's too: a row that lacks it, or spans lines in a quoted cell, is refused.
    Always,
    /// Some lines': where a row's line ends with it, its empty last cell is no cell.
    Sometimes,
}

/// A cell's text: a slice of the body (its range), or text of its own (a quoted cell's, unescaped).
enum Text<'a> {
    Body(usize, usize),
    Own(&'a str),
}

/// One column's Arrow string views, and which of its cells are null (empty).
struct Column {
    views: Vec<u128>,
    nulls: NullBufferBuilder,
}

impl Column {
    fn new(capacity: usize) -> Self {
        Self { views: Vec::with_capacity(capacity), nulls: NullBufferBuilder::new(capacity) }
    }

    fn null(&mut self) {
        self.views.push(0);
        self.nulls.append_null();
    }

    fn finish(mut self, buffers: &Arc<[Buffer]>) -> StringViewArray {
        // SAFETY: every view is one `Grid::view` made: of text no longer than an inline view holds, or of a range of
        // buffer 0 (the piece of the body split, valid UTF-8 checked whole and cut after a LF, the range at its
        // characters' boundaries: the piece's ends, or a separator's, quote's or line break's, each whole characters)
        // or of buffer 1 (`held`, whole `str`s appended); a null's view is the empty one. So
        // `StringViewArray::try_new` would not error, as `new_unchecked` requires; `tests/test_native.py` reads every
        // view back through polars.
        #[allow(unsafe_code)]
        unsafe {
            StringViewArray::new_unchecked(ScalarBuffer::from(self.views), Arc::clone(buffers), self.nulls.finish())
        }
    }
}

/// The most bytes of text an Arrow view holds inline.
const INLINE: usize = 12;

/// A piece of a body's rows, built column by column as they are split. Each cell is an Arrow view: text of 12 bytes or
/// fewer inline, a longer slice of the body a view into the piece's bytes, and a quoted cell's unescaped text a view
/// into `held`.
struct Grid<'a> {
    text: &'a str,
    /// Where the piece starts in `text`, from which a view's offset into its bytes counts.
    base: usize,
    /// Where each row the split started starts, from `base`: a whole row's, and one refused or run out.
    starts: Vec<u32>,
    held: Vec<u8>,
    columns: Vec<Column>,
    widths: Vec<i64>,
    raw: Column,
    numbers: Vec<i64>,
    /// The most cells the rows may hold, padded to the widest, each column [`COLUMN`] more ([`bound`]).
    bound: usize,
    /// The first line of the first row as wide as the widest.
    widest: i64,
}

impl Grid<'_> {
    /// Whether the rows up to the current one, padded to *width* columns, would pass the bound.
    fn past(&self, width: usize) -> bool {
        (self.widths.len() + 1 + COLUMN).saturating_mul(width) > self.bound
    }

    /// The view of *text*.
    #[expect(
        clippy::inline_always,
        reason = "measured: a call a cell, as `#[inline]` leaves it, costs a split a fifth more"
    )]
    #[inline(always)]
    fn view(&mut self, text: &Text<'_>) -> u128 {
        match *text {
            Text::Body(from, to) => make_view(&self.text.as_bytes()[from..to], 0, (from - self.base) as u32),
            // Text an inline view holds whole needs no copy in `held`: its block and offset are never read.
            Text::Own(value) if value.len() <= INLINE => make_view(value.as_bytes(), 1, 0),
            Text::Own(value) => {
                let at = self.held.len() as u32;
                self.held.extend_from_slice(value.as_bytes());
                make_view(value.as_bytes(), 1, at)
            }
        }
    }

    /// Set the current row's *at*th cell (from 0), null where empty, opening its column (null above) if it is new; the
    /// row's first line is *number*. A column the rows padded to would pass the bound is refused before it is opened.
    #[expect(
        clippy::inline_always,
        reason = "measured: a call a cell, as `#[inline]` leaves it, costs a split a fifth more"
    )]
    #[inline(always)]
    fn cell(&mut self, at: usize, text: &Text<'_>, number: i64) -> Result<(), Refusal> {
        if at == self.columns.len() {
            self.open(at, number)?;
        }
        if matches!(*text, Text::Body(from, to) if from == to) || matches!(*text, Text::Own("")) {
            self.columns[at].null();
        } else {
            let view = self.view(text);
            let column = &mut self.columns[at];
            column.views.push(view);
            column.nulls.append_non_null();
        }
        Ok(())
    }

    /// Open the column *at*, null above, or refuse it past the bound: off the hot path, as a row's cells are set.
    #[cold]
    #[inline(never)]
    fn open(&mut self, at: usize, number: i64) -> Result<(), Refusal> {
        if self.past(at + 1) {
            return Err(Refusal::Wide { row: number });
        }
        self.widest = number;
        // Room for a cell a line, while the columns' room stays within the bound: a wide row's others grow.
        let lines = self.widths.capacity();
        let mut column = Column::new(if lines.saturating_mul(at + 1) <= self.bound { lines } else { 0 });
        for _ in 0..self.widths.len() {
            column.null();
        }
        self.columns.push(column);
        Ok(())
    }

    /// End the current row of *cells* cells, its text *raw*: a blank line is one empty cell, a column it lacks null. A
    /// row the grid padded to its widest would pass the bound for is refused, naming the widest.
    fn end(&mut self, cells: usize, raw: &Text<'_>, number: i64) -> Result<(), Refusal> {
        let width = cells.max(1);
        if cells == 0 {
            self.cell(0, &Text::Own(""), number)?;
        }
        if self.past(self.columns.len()) {
            return Err(Refusal::Wide { row: self.widest });
        }
        for column in &mut self.columns[width..] {
            column.null();
        }
        self.widths.push(width as i64);
        let view = self.view(raw);
        self.raw.views.push(view);
        self.raw.nulls.append_non_null();
        self.numbers.push(number);
        Ok(())
    }

    /// The rows as a batch of *schema* ([`schema`]), a column past the piece's own null, its views into *body* (the
    /// piece's bytes), each row's first line *lines* on.
    ///
    /// A column the piece opened past *schema*'s is a row's that is not kept, null in the rest, and a cell past the
    /// whole rows a row's refused or run out in, which is not kept either.
    fn batch(mut self, schema: &SchemaRef, body: Buffer, lines: i64) -> RecordBatch {
        let (rows, width) = (self.widths.len(), schema.fields().len() - 3);
        let buffers: Arc<[Buffer]> = Arc::from([body, Buffer::from_vec(self.held)]);
        let mut arrays: Vec<ArrayRef> = Vec::with_capacity(width + 3);
        self.columns.truncate(width);
        let own = self.columns.len();
        arrays.extend(
            self.columns.into_iter().map(|column| Arc::new(column.finish(&buffers).slice(0, rows)) as ArrayRef),
        );
        arrays.extend((own..width).map(|_| new_null_array(&DataType::Utf8View, rows)));
        if lines > 0 {
            for number in &mut self.numbers {
                *number += lines;
            }
        }
        arrays.push(Arc::new(Int64Array::from(self.widths)));
        arrays.push(Arc::new(self.raw.finish(&buffers)));
        arrays.push(Arc::new(Int64Array::from(self.numbers)));
        if cfg!(debug_assertions) {
            for array in &arrays {
                array.to_data().validate_full().expect("views as `Column::finish` says");
            }
        }
        RecordBatch::try_new(Arc::clone(schema), arrays).expect("columns of one length, as built")
    }
}

/// The schema of a body's rows of *width* cells at most: the cell columns `0`, `1`, ..., then `width`, `raw` and
/// `number`.
fn schema(width: usize) -> SchemaRef {
    let cells = (0..width).map(|at| Field::new(at.to_string(), DataType::Utf8View, true));
    let rest = [("width", DataType::Int64), ("raw", DataType::Utf8View), ("number", DataType::Int64)];
    Arc::new(Schema::new(cells.chain(rest.map(|(name, dtype)| Field::new(name, dtype, false))).collect::<Vec<_>>()))
}

/// A quoted cell's text: one slice of the body, or the text gathered in `held`.
enum Quoted {
    Slice(usize, usize),
    Held,
}

/// The scan over one body.
struct Splitter<'a> {
    text: &'a str,
    bytes: &'a [u8],
    sep: &'a [u8],
    quote: Option<&'a [u8]>,
    strict: bool,
    closing: Closing,
    /// The bytes that may end an unquoted cell: the separator's first, CR and LF.
    stops: [bool; 256],
    at: usize,
    /// The line the scan is on, from 1.
    line: i64,
    /// A quoted cell's text where it is no one slice of the body (a doubled quote, text after its closing quote).
    held: String,
    /// Whether a quoted cell ran to the text's end: a piece's end, inside the cell, where the body goes on.
    ran_out: bool,
}

impl<'a> Splitter<'a> {
    /// Whether *what*, the separator or the quote, stands at *at*: one byte compared, for most.
    #[inline]
    fn is(&self, at: usize, what: &[u8]) -> bool {
        self.bytes.get(at) == Some(&what[0]) && (what.len() == 1 || self.bytes[at..].starts_with(what))
    }

    /// The length of the line break at *at*: an LF's 1, a CRLF's 2, else 0 (a lone CR is text).
    fn line_break(&self, at: usize) -> usize {
        match self.bytes.get(at) {
            Some(b'\n') => 1,
            Some(b'\r') if self.bytes.get(at + 1) == Some(&b'\n') => 2,
            _ => 0,
        }
    }

    fn lines_in(piece: &str) -> i64 {
        memchr::memchr_iter(b'\n', piece.as_bytes()).count() as i64
    }

    /// Where an unquoted cell starting at *from* ends: at a separator, a line break, or the body's end.
    fn unquoted_end(&self, from: usize) -> usize {
        let mut at = from;
        while let Some(&byte) = self.bytes.get(at) {
            if self.stops[usize::from(byte)] && (self.line_break(at) > 0 || self.is(at, self.sep)) {
                return at;
            }
            at += 1;
        }
        at
    }

    /// Consume what ends a cell at the scan, the separator or a line break; `true` where the row ends there.
    fn row_ends(&mut self) -> bool {
        if self.at == self.bytes.len() {
            return true;
        }
        let brk = self.line_break(self.at);
        if brk > 0 {
            self.at += brk;
            self.line += 1;
            return true;
        }
        self.at += self.sep.len();
        false
    }

    /// Read a quoted cell whose opening quote the scan has passed, as `csv`'s `IN_QUOTED_FIELD` does.
    fn quoted(&mut self, quote: &[u8], row: i64) -> Result<Quoted, Refusal> {
        let start = self.at;
        let mut held = false;
        self.held.clear();
        loop {
            let Some(found) = memchr::memmem::find(&self.bytes[self.at..], quote) else {
                // The body ends inside the cell: `csv`'s "unexpected end of data", or loosely the cell runs to the end.
                self.ran_out = true;
                let piece = &self.text[self.at..];
                self.line += Self::lines_in(piece);
                if self.strict {
                    return Err(Refusal::Cut { row });
                }
                self.at = self.bytes.len();
                if held {
                    self.held.push_str(piece);
                    return Ok(Quoted::Held);
                }
                return Ok(Quoted::Slice(start, self.at));
            };
            let close = self.at + found;
            let piece = &self.text[self.at..close];
            self.line += Self::lines_in(piece);
            self.at = close + quote.len();
            let doubled = self.at < self.bytes.len() && self.is(self.at, quote);
            let closed = self.at == self.bytes.len() || self.line_break(self.at) > 0 || self.is(self.at, self.sep);
            if closed && !held {
                return Ok(Quoted::Slice(start, close));
            }
            if !doubled && !closed && self.strict {
                return Err(Refusal::Expected { row });
            }
            if held {
                self.held.push_str(piece);
            } else {
                self.held.push_str(&self.text[start..close]);
                held = true;
            }
            if closed {
                return Ok(Quoted::Held);
            }
            if doubled {
                // A doubled quote is one quote of the cell's text.
                self.held.push_str(&self.text[self.at..self.at + quote.len()]);
                self.at += quote.len();
                continue;
            }
            // Loose: what follows the closing quote is the cell's text, to its end, any quote in it text too.
            let end = self.unquoted_end(self.at);
            self.held.push_str(&self.text[self.at..end]);
            self.at = end;
            return Ok(Quoted::Held);
        }
    }

    /// Read the row at the scan into *grid*, a separator closing its line dropped with its empty cell (*closing*).
    fn row(&mut self, grid: &mut Grid<'_>) -> Result<(), Refusal> {
        let (start, number) = (self.at, self.line);
        grid.starts.push((start - grid.base) as u32);
        let brk = self.line_break(self.at);
        let mut cells = 0;
        // Whether the row's line ends with the closing separator.
        let mut closed = false;
        if brk > 0 {
            // A blank line: `csv` reads no cells.
            self.at += brk;
            self.line += 1;
        } else {
            loop {
                if let Some(quote) = self.quote.filter(|q| self.is(self.at, q)) {
                    self.at += quote.len();
                    match self.quoted(quote, number)? {
                        Quoted::Slice(from, to) => grid.cell(cells, &Text::Body(from, to), number)?,
                        Quoted::Held => grid.cell(cells, &Text::Own(&self.held), number)?,
                    }
                } else {
                    let end = self.unquoted_end(self.at);
                    if end == self.at && cells > 0 && self.closing != Closing::Never && self.ends_line(end) {
                        // The empty cell past a closing separator, which is no cell of the row.
                        closed = true;
                        self.row_ends();
                        break;
                    }
                    grid.cell(cells, &Text::Body(self.at, end), number)?;
                    self.at = end;
                }
                cells += 1;
                if self.row_ends() {
                    break;
                }
            }
        }
        if self.closing == Closing::Always && (!closed || self.spans(number)) {
            return Err(Refusal::Unclosed { row: number });
        }
        grid.end(cells, &self.raw(start, self.at), number)
    }

    /// Whether the row just read, from the line *number*, spans lines (a quoted cell holding a line break).
    fn spans(&self, number: i64) -> bool {
        let broken = self.at > 0 && self.bytes[self.at - 1] == b'\n'; // the row's own line break, past it
        self.line - number > i64::from(broken)
    }

    /// Whether a line ends at *at*: a line break, or the body's end.
    fn ends_line(&self, at: usize) -> bool {
        at == self.bytes.len() || self.line_break(at) > 0
    }

    /// The row's text from *start* to *end*, less the line breaks it ends with (`str.rstrip("\r\n")`, a lone CR kept).
    fn raw(&self, start: usize, mut end: usize) -> Text<'a> {
        while end > start {
            match self.bytes[end - 1] {
                b'\n' => end -= 1,
                b'\r' if self.bytes.get(end) == Some(&b'\n') => end -= 1,
                _ => break,
            }
        }
        Text::Body(start, end)
    }
}

/// How a body's rows are split: at *sep*, a cell quoted with *quote*, as *strict* and *closing* say ([`split`]).
struct Dialect<'a> {
    sep: &'a [u8],
    quote: Option<&'a [u8]>,
    strict: bool,
    closing: Closing,
    /// The bytes that may end an unquoted cell: the separator's first, CR and LF.
    stops: [bool; 256],
}

/// A piece of a body's rows, split as though a row starts at its first byte.
struct Piece<'a> {
    grid: Grid<'a>,
    /// The piece's bytes, which its views point into.
    body: Buffer,
    /// The line breaks the piece holds, by which the pieces after it number their lines.
    lines: i64,
    /// Whether its last row ran on past its end inside a quoted cell, the body going on.
    ran_out: bool,
    refusal: Option<Refusal>,
}

impl Piece<'_> {
    /// The rows of its split a row's start found in it is trusted to: those before the one it ran out or refused in.
    fn trusted(&self) -> usize {
        if self.ran_out || self.refusal.is_some() { self.grid.starts.len() - 1 } else { self.grid.widths.len() }
    }

    /// The cells its grid holds, as the bound counts them.
    fn cells(&self) -> usize {
        (self.grid.widths.len() + COLUMN).saturating_mul(self.grid.columns.len())
    }
}

/// A splitter of *text* from *from*, its lines numbered from 1, and its grid, held to *bound* cells, room for *rows*.
fn splitter<'a>(
    text: &'a str,
    from: usize,
    dialect: &Dialect<'a>,
    bound: usize,
    rows: usize,
) -> (Splitter<'a>, Grid<'a>) {
    let splitter = Splitter {
        text,
        bytes: text.as_bytes(),
        sep: dialect.sep,
        quote: dialect.quote,
        strict: dialect.strict,
        closing: dialect.closing,
        stops: dialect.stops,
        at: from,
        line: 1,
        held: String::new(),
        ran_out: false,
    };
    let grid = Grid {
        text,
        base: from,
        starts: Vec::with_capacity(rows),
        held: Vec::new(),
        raw: Column::new(rows),
        columns: Vec::new(),
        widths: Vec::with_capacity(rows),
        numbers: Vec::with_capacity(rows),
        bound,
        widest: 1,
    };
    (splitter, grid)
}

/// Split the rows of *text* from *from*, a row's start or a cut, to *to*, a line's end or the body's, held to *bound*
/// cells, as far as the first refusal.
fn piece<'a>(text: &'a str, from: usize, to: usize, dialect: &Dialect<'a>, bound: usize) -> Piece<'a> {
    let bytes = &text.as_bytes()[from..to];
    let lines = memchr::memchr_iter(b'\n', bytes).count();
    // The splitter's text ends with the piece, so a row running on past it runs out.
    let (mut splitter, mut grid) = self::splitter(&text[..to], from, dialect, bound, lines + 1);
    let mut refusal = None;
    while splitter.at < to && refusal.is_none() {
        refusal = splitter.row(&mut grid).err();
    }
    let ran_out = splitter.ran_out && to < text.len();
    Piece { grid, body: Buffer::from(bytes), lines: lines as i64, ran_out, refusal }
}

/// The piece of *pieces*, cut at *cuts*, whose split starts a row at *at* that it is trusted for, and the row.
fn found(at: usize, cuts: &[usize], pieces: &[Piece<'_>]) -> Option<(usize, usize)> {
    let of = cuts.partition_point(|&cut| cut <= at) - 1;
    let piece = pieces.get(of)?;
    let row = piece.grid.starts[..piece.trusted()].binary_search(&((at - cuts[of]) as u32)).ok()?;
    Some((of, row))
}

/// Split the rows of *text* from *from*, a row's start no piece's split is trusted at, until one ends where a piece's
/// split starts a row it is trusted for, or the body ends: the rows between, as a piece of their own, held to *bound*.
fn patch<'a>(
    text: &'a str,
    from: usize,
    cuts: &[usize],
    pieces: &[Piece<'_>],
    dialect: &Dialect<'a>,
    bound: usize,
) -> Piece<'a> {
    let (mut splitter, mut grid) = self::splitter(text, from, dialect, bound, 0);
    let mut refusal = None;
    while splitter.at < text.len() && refusal.is_none() {
        refusal = splitter.row(&mut grid).err();
        if found(splitter.at, cuts, pieces).is_some() {
            break;
        }
    }
    let body = Buffer::from(&text.as_bytes()[from..splitter.at]);
    Piece { grid, body, lines: splitter.line - 1, ran_out: false, refusal }
}

/// The smallest body cut in pieces, a thread a core: a smaller one splits on one in under 2 ms.
const IN_PIECES: usize = 1 << 20;

/// The fewest bytes a piece holds, but the last: a thread costs some 20 us, a piece of this many some 400.
const PIECE: usize = 1 << 18;

/// Where *bytes* is cut in pieces of *size* bytes or more: after the first LF that many bytes past the cut before,
/// from the start to the end.
fn cuts(bytes: &[u8], size: usize) -> Vec<usize> {
    let mut cuts = vec![0];
    while let Some(found) = bytes.get(cuts[cuts.len() - 1] + size - 1..).and_then(|rest| memchr::memchr(b'\n', rest)) {
        let cut = cuts[cuts.len() - 1] + size + found;
        if cut >= bytes.len() {
            break;
        }
        cuts.push(cut);
    }
    cuts.push(bytes.len());
    cuts
}

/// Rows kept of a piece: which (its place in the pieces, the patches after them), from a row to a row, and the lines
/// before its first line.
type Kept = (usize, std::ops::Range<usize>, i64);

/// The rows of *text* in the pieces *cuts* cuts it in, each split on a thread a core, as batches in order, or `None`
/// for a grid past its bound, which *text* split whole refuses as it is refused.
///
/// The pieces are taken in turn from a row's start each is found to start (the first piece's first byte): a piece's
/// rows from there to the one it ran out or refused in. A row run out is split again, on this thread ([`patch`]), on
/// to a row's start a piece is trusted at; a refusal from a row's start is the body's.
fn in_pieces(text: &str, cuts: &[usize], dialect: &Dialect<'_>) -> Result<Option<Vec<RecordBatch>>, Refusal> {
    let count = cuts.len() - 1;
    // A unit is a piece, its bytes the cells `parallel` weighs threads by: a byte splits faster than a cell is typed.
    let pieces = crate::parallel(count, text.len(), |at| {
        let (from, to) = (cuts[at], cuts[at + 1]);
        piece(text, from, to, dialect, bound(to - from))
    });
    let offsets: Vec<i64> =
        pieces.iter().scan(0, |lines, piece| Some(std::mem::replace(lines, *lines + piece.lines))).collect();
    // A patch is held to what the body's bound leaves the grids split before it, so the grids held at once stay in it.
    let mut held = pieces.iter().map(Piece::cells).fold(0, usize::saturating_add);
    let mut kept: Vec<Kept> = Vec::new();
    let mut patches = Vec::new();
    let mut at = 0;
    while at < text.len() {
        let (refusal, lines) = if let Some((of, row)) = found(at, cuts, &pieces) {
            let piece = &pieces[of];
            let trusted = piece.trusted();
            kept.push((of, row..trusted, offsets[of]));
            if piece.ran_out {
                at = cuts[of] + piece.grid.starts[trusted] as usize;
                continue;
            }
            at = cuts[of + 1];
            (piece.refusal.clone(), offsets[of])
        } else {
            let of = cuts.partition_point(|&cut| cut <= at) - 1;
            let lines = offsets[of] + memchr::memchr_iter(b'\n', &text.as_bytes()[cuts[of]..at]).count() as i64;
            let patch = patch(text, at, cuts, &pieces, dialect, bound(text.len()).saturating_sub(held));
            held = held.saturating_add(patch.cells());
            at += patch.body.len();
            kept.push((count + patches.len(), 0..patch.grid.widths.len(), lines));
            let refusal = patch.refusal.clone();
            patches.push(patch);
            (refusal, lines)
        };
        match refusal {
            Some(Refusal::Wide { .. }) => return Ok(None),
            Some(refusal) => return Err(refusal.after(lines)),
            None => {}
        }
    }
    let mut pieces: Vec<Option<Piece>> = pieces.into_iter().chain(patches).map(Some).collect();
    let mut widest = 0;
    for (of, rows, _) in &kept {
        let widths = &pieces[*of].as_ref().expect("a piece kept").grid.widths[rows.clone()];
        widest = widths.iter().copied().fold(widest, i64::max);
    }
    let width = usize::try_from(widest).expect("a row of no fewer cells than none");
    let rows = kept.iter().map(|(_, rows, _)| rows.len()).sum::<usize>();
    // Each piece builds its own columns, so each is charged a column's cost: a body too wide for that is split whole.
    if (rows + kept.len() * COLUMN).saturating_mul(width) > bound(text.len()) {
        return Ok(None);
    }
    let schema = schema(width);
    let batches = kept.into_iter().map(|(of, rows, lines)| {
        let piece = pieces[of].take().expect("a piece is kept once");
        piece.grid.batch(&schema, piece.body, lines).slice(rows.start, rows.len())
    });
    Ok(Some(batches.collect()))
}

/// Split *text* into its rows at *sep*, a cell quoted with *quote* (`None`: nothing is quoted), each one character, the
/// separator closing its lines as *closing* says: a batch for each piece it is cut in, of *size* bytes or more (by
/// default a piece a core, of a body of 1 MiB or more), the batches' rows the body's in order.
///
/// With *strict*, a quote out of place is refused as `csv` refuses it; without, it is text (`csv`'s `strict` off).
pub fn split(
    text: &str,
    sep: &str,
    quote: Option<&str>,
    strict: bool,
    closing: Closing,
    size: Option<usize>,
) -> Result<Vec<RecordBatch>, Refusal> {
    let mut stops = [false; 256];
    for byte in [sep.as_bytes()[0], b'\r', b'\n'] {
        stops[usize::from(byte)] = true;
    }
    let dialect = Dialect { sep: sep.as_bytes(), quote: quote.map(str::as_bytes), strict, closing, stops };
    // `split_csv` refuses a longer body: a view's 32-bit offset would wrap, which `Column::finish` relies on it not to.
    assert!(u32::try_from(text.len()).is_ok(), "a body of under 4 GiB, as a view's offset reaches");
    let size = size.unwrap_or(if text.len() < IN_PIECES { text.len() } else { PIECE.max(text.len() / crate::cores()) });
    let cuts = cuts(text.as_bytes(), size.max(1));
    if cuts.len() > 2
        && let Some(batches) = in_pieces(text, &cuts, &dialect)?
    {
        return Ok(batches);
    }
    let whole = piece(text, 0, text.len(), &dialect, bound(text.len()));
    if let Some(refusal) = whole.refusal {
        return Err(refusal);
    }
    let schema = schema(whole.grid.columns.len());
    Ok(vec![whole.grid.batch(&schema, whole.body, 0)])
}
