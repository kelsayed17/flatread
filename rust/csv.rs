//! Delimited text, split as Python's `csv.reader` splits the body's lines split at LF.
//!
//! The state machine is `CPython`'s `Modules/_csv.c` (`parse_process_char`) for `QUOTE_MINIMAL` or `QUOTE_NONE`,
//! `doublequote`, no escape character and no `skipinitialspace`, with one difference flatread has always made: a CR
//! that ends no CRLF is a cell's text, as polars reads it, where `csv` would refuse it. A file whose lines close with
//! a separator past their last cell ([`Closing`]) has that separator's empty cell dropped as each row is split, never
//! inside a quoted cell. `tests/test_native.py` holds it to `csv` itself.

use std::sync::Arc;

use arrow_array::builder::make_view;
use arrow_array::{Array, ArrayRef, Int64Array, RecordBatch, StringViewArray};
use arrow_buffer::{Buffer, NullBufferBuilder, ScalarBuffer};
use arrow_schema::{DataType, Field, Schema};

/// Why a body is no delimited text, at the row whose first line is *row* (from 1).
#[derive(Debug, PartialEq, Eq)]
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

/// The most cells a body of *bytes* bytes is split into, its rows padded to the widest and each column counted as
/// [`COLUMN`] more: 16 a byte, and 2^20 for a smaller body. Rows as wide as each other hold at most a cell a byte (and
/// one), each cell the separator's or the line break's; ragged ones pad past it, as a header, a row of *n* commas and
/// *n* short rows hold n² cells in 3n bytes.
pub fn bound(bytes: usize) -> usize {
    bytes.saturating_mul(16).max(1 << 20)
}

/// What a column costs beside its cells, in cells: its builders, array and field take some 640 bytes, a view 16. A
/// body of commas alone, one cell a byte, would otherwise take 40 times the bytes its cells do.
const COLUMN: usize = 40;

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
        // buffer 0 (the body, valid UTF-8 checked whole, the range at its characters' boundaries: the body's ends, or
        // a separator's, quote's or line break's, each whole characters) or of buffer 1 (`held`, whole `str`s
        // appended); a null's view is the empty one. So `StringViewArray::try_new` would not error, as
        // `new_unchecked` requires; `tests/test_native.py` reads every view back through polars.
        #[allow(unsafe_code)]
        unsafe {
            StringViewArray::new_unchecked(ScalarBuffer::from(self.views), Arc::clone(buffers), self.nulls.finish())
        }
    }
}

/// The most bytes of text an Arrow view holds inline.
const INLINE: usize = 12;

/// A body's rows, built column by column as they are split. Each cell is an Arrow view: text of 12 bytes or fewer
/// inline, a longer slice of the body a view into it, and a quoted cell's unescaped text a view into `held`.
struct Grid<'a> {
    text: &'a str,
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
    fn view(&mut self, text: &Text<'_>) -> u128 {
        match *text {
            Text::Body(from, to) => make_view(&self.text.as_bytes()[from..to], 0, from as u32),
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
    fn cell(&mut self, at: usize, text: &Text<'_>, number: i64) -> Result<(), Refusal> {
        if at == self.columns.len() {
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

    /// The rows as one batch: the cell columns `0`, `1`, ..., then `width`, `raw` and `number`.
    fn batch(self) -> RecordBatch {
        let buffers: Arc<[Buffer]> = Arc::from([Buffer::from(self.text.as_bytes()), Buffer::from_vec(self.held)]);
        let mut fields = Vec::with_capacity(self.columns.len() + 3);
        let mut arrays: Vec<ArrayRef> = Vec::with_capacity(self.columns.len() + 3);
        for (at, column) in self.columns.into_iter().enumerate() {
            fields.push(Field::new(at.to_string(), DataType::Utf8View, true));
            arrays.push(Arc::new(column.finish(&buffers)));
        }
        for (name, array) in [
            ("width", Arc::new(Int64Array::from(self.widths)) as ArrayRef),
            ("raw", Arc::new(self.raw.finish(&buffers))),
            ("number", Arc::new(Int64Array::from(self.numbers))),
        ] {
            fields.push(Field::new(name, array.data_type().clone(), false));
            arrays.push(array);
        }
        if cfg!(debug_assertions) {
            for array in &arrays {
                array.to_data().validate_full().expect("views as `Column::finish` says");
            }
        }
        RecordBatch::try_new(Arc::new(Schema::new(fields)), arrays).expect("columns of one length, as built")
    }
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

/// Split *text* into its rows at *sep*, a cell quoted with *quote* (`None`: nothing is quoted), each one character, the
/// separator closing its lines as *closing* says.
///
/// With *strict*, a quote out of place is refused as `csv` refuses it; without, it is text (`csv`'s `strict` off).
pub fn split(
    text: &str,
    sep: &str,
    quote: Option<&str>,
    strict: bool,
    closing: Closing,
) -> Result<RecordBatch, Refusal> {
    let mut stops = [false; 256];
    for byte in [sep.as_bytes()[0], b'\r', b'\n'] {
        stops[usize::from(byte)] = true;
    }
    let rows = memchr::memchr_iter(b'\n', text.as_bytes()).count() + 1;
    let mut splitter = Splitter {
        text,
        bytes: text.as_bytes(),
        sep: sep.as_bytes(),
        quote: quote.map(str::as_bytes),
        strict,
        closing,
        stops,
        at: 0,
        line: 1,
        held: String::new(),
    };
    // `split_csv` refuses a longer body: a view's 32-bit offset would wrap, which `Column::finish` relies on it not to.
    assert!(u32::try_from(text.len()).is_ok(), "a body of under 4 GiB, as a view's offset reaches");
    let mut grid = Grid {
        text,
        held: Vec::new(),
        raw: Column::new(rows),
        columns: Vec::new(),
        widths: Vec::with_capacity(rows),
        numbers: Vec::with_capacity(rows),
        bound: bound(text.len()),
        widest: 1,
    };
    while splitter.at < text.len() {
        splitter.row(&mut grid)?;
    }
    Ok(grid.batch())
}
