//! A workbook's sheets read by calamine, each in one parse: every cell's kind, text and value, as Arrow columns.
//!
//! An `.xlsx` sheet is streamed cell by cell (calamine's `worksheet_cells_reader`), so a sheet declaring a huge span
//! allocates nothing for it: only the cells it holds are kept, and a span of them past its [`Bounds`], or a cell past
//! Excel's last row or column, is refused as it is found. Each part calamine reads of an `.xlsx`, as it opens it and
//! as it reads a sheet, is held to the bytes it inflates to before calamine reads it, and its shared strings to their
//! count (`rust/xlsx.rs`). An `.xls` workbook (BIFF5 and BIFF8) is built by calamine as it opens, every sheet's cells
//! at once: flatread bounds its sheets before (`rust/xls.rs`).
//!
//! A sheet's grid is its rows from the first, to its last holding a cell, and its columns from the first holding one
//! to the last: each cell a text, a number, a boolean or a moment (a date or time cell, on Excel's serial days), its
//! text beside it. A cell of spaces alone keeps its text but no kind, so a row's rules read it as empty and a field
//! read as written reads its spaces; an error cell (`#N/A`) that one of the reader's words for none names holds
//! nothing, and any other error cell is refused, as is a date cell on Excel's day 60, 1900-02-29, or one of no date
//! (a year past 9999).

use std::borrow::Cow;
use std::fmt::Write;
use std::io::Cursor;
use std::sync::Arc;

use arrow_array::builder::{Float64Builder, StringViewBuilder, TimestampMicrosecondBuilder, UInt8Builder};
use arrow_array::{Array, ArrayRef, RecordBatch};
use arrow_schema::{DataType, Field, Schema, TimeUnit};
use calamine::{Data, DataRef, Reader, Xls, Xlsx};

use crate::xlsx::{self, Limits};

/// The most cells a sheet's grid holds, its rows by its columns, and the most columns: `flatread._excel`'s own bounds,
/// which it bounds an `.xls` sheet by before it opens (2^23 cells and Excel's 16,384 columns).
#[derive(Clone, Copy)]
pub struct Bounds {
    pub cells: usize,
    pub columns: usize,
    /// The workbook's bytes: a grid's rows, each of its columns counted as what a read spends on it beside its cells
    /// ([`crate::csv::SHEET_COLUMN`]), are held to the cells a CSV body of as many bytes is split into
    /// ([`crate::csv::bound`]).
    pub bytes: usize,
}

/// Milliseconds in a day, and the days from Excel's day 0, 1899-12-30, to the Unix epoch.
const DAY: i64 = 86_400_000;
const DAY_MS: f64 = 86_400_000.0;
const EPOCH_DAYS: i64 = 25_569;
const EPOCH_MS: f64 = 25_569.0 * DAY_MS;
/// The days a 1904 workbook's serials count from 1904-01-01, past the 1900 system's.
const DAYS_1904: f64 = 1_462.0;
/// The moments a date holds, in Unix milliseconds: 0001-01-01 to 9999-12-31 23:59:59.999, Python's years.
const FIRST_MS: f64 = -62_135_596_800_000.0;
const LAST_MS: f64 = 253_402_300_799_999.0;
/// Excel's day 60, 1900-02-28 as calamine reads it, in Unix days.
const DAY_60: i64 = 60 - EPOCH_DAYS;
/// The bound below which a whole number's text is its `i64`'s.
const EXACT_INT: f64 = 9_007_199_254_740_992.0;
/// Excel's sheet, 1,048,576 rows by 16,384 columns (`XFD1048576`): no workbook holds a cell past it, and one calamine
/// places past it, its reference's arithmetic wrapping at 2^32, would size the grid's columns by its place.
const EXCEL_ROWS: u32 = 1 << 20;
const EXCEL_COLUMNS: u32 = 1 << 14;
/// A cell's kind in the grid, a byte: its place among `flatread._model.Kind`'s, text, number, bool and moment.
const TEXT: u8 = 0;
const NUMBER: u8 = 1;
const BOOL: u8 = 2;
const MOMENT: u8 = 3;

/// A workbook open in calamine; an `.xlsx` beside its zip as flatread read it, its sheets paired with their parts as
/// calamine pairs them, and how far its parts are read, each sheet's checked before calamine reads it.
pub enum Book {
    Xlsx { book: Box<Xlsx<Cursor<Arc<[u8]>>>>, opened: xlsx::Opened, limits: Limits },
    Xls(Xls<Cursor<Arc<[u8]>>>),
}

/// Why a sheet is not read: calamine's error, or a cell the grid refuses (its message, and its row from 1).
pub enum Failure {
    Calamine(String),
    Refused(String, Option<u32>),
}

impl<E: std::fmt::Display> From<E> for Failure {
    fn from(error: E) -> Self {
        Failure::Calamine(error.to_string())
    }
}

/// Open *body* as an `.xlsx` (a zip) or an `.xls` (a compound document), by the bytes it opens with: an `.xlsx` whose
/// parts calamine reads as it opens it pass *limits* (refused as [`Failure::Refused`]).
pub fn open(body: Arc<[u8]>, limits: Limits) -> Result<Book, Failure> {
    if body.starts_with(b"PK") {
        let opened = xlsx::open(&body, limits).map_err(|message| Failure::Refused(message, None))?;
        let book = Box::new(Xlsx::new(Cursor::new(body))?);
        Ok(Book::Xlsx { book, opened, limits })
    } else {
        Ok(Book::Xls(Xls::new(Cursor::new(body))?))
    }
}

impl Book {
    pub fn sheet_names(&self) -> Vec<String> {
        match self {
            Book::Xlsx { book, .. } => book.sheet_names(),
            Book::Xls(book) => book.sheet_names(),
        }
    }
}

/// A cell's value, as the grid keeps it.
enum Value<'a> {
    Text(Cow<'a, str>),
    Number(f64),
    Bool(bool),
    /// A date or time cell's moment, in Unix milliseconds.
    Moment(i64),
    /// A cell in the grid that holds nothing: an error a word for none names.
    Blank,
}

impl Value<'_> {
    /// The bytes of the cell's text as the grid writes it, at most: a number's whole digits and its sign (a byte more,
    /// for `log10`'s rounding), 2 for a zero and 24 for any other (a fraction's most, plain or scientific).
    fn text_len(&self) -> usize {
        match self {
            Value::Text(text) => text.len(),
            Value::Number(number) if *number == 0.0 => 2,
            Value::Number(number) if number.fract() == 0.0 => digits(*number) + 2,
            Value::Number(_) => 24,
            Value::Bool(_) => 5,
            Value::Moment(_) => 23,
            Value::Blank => 0,
        }
    }
}

/// The digits of the whole number *number*, not 0, or one fewer where `log10` rounds a power of ten's down.
#[expect(clippy::cast_sign_loss, reason = "a whole number not 0 is 1 or more apart from 0: its log10 is 0 or more")]
fn digits(number: f64) -> usize {
    number.abs().log10() as usize + 1
}

/// The cells of one column of the sheet, each by its row from 0, in the order the sheet writes them.
#[derive(Default)]
struct Column<'a> {
    cells: Vec<(u32, Value<'a>)>,
    /// Whether each cell's row is past the one before: a sheet writes them so, but for rows out of order or a cell
    /// written twice, whose last writing is the cell, as calamine keeps it.
    ordered: bool,
}

/// The cells of a sheet, column by column, as they are found, and the cells the workbook's sheets read before it span
/// and the text they hold, this sheet's cells' with them (`text`, each cell's counted twice, [`crate::csv::text_bound`]).
struct Cells<'a> {
    columns: Vec<Column<'a>>,
    rows: usize,
    first: usize,
    last: usize,
    held: usize,
    nulls: &'a [String],
    is_1904: bool,
    bounds: Bounds,
    spanned: usize,
    text: usize,
}

/// The name Excel gives the cell at *row* and column *at* (both from 0): `A1`.
fn address(row: u32, at: u32) -> String {
    let mut letters = Vec::new();
    let mut number = at + 1;
    while number > 0 {
        letters.push(b'A' + ((number - 1) % 26) as u8);
        number = (number - 1) / 26;
    }
    letters.reverse();
    format!("{}{}", String::from_utf8_lossy(&letters), row + 1)
}

impl<'a> Cells<'a> {
    fn new(nulls: &'a [String], is_1904: bool, bounds: Bounds, spanned: usize, text: usize) -> Self {
        let (columns, first) = (Vec::new(), usize::MAX);
        Self { columns, rows: 0, first, last: 0, held: 0, nulls, is_1904, bounds, spanned, text }
    }

    /// The cells the sheet's grid spans: its rows by its columns.
    fn span(&self) -> usize {
        if self.held == 0 { 0 } else { self.rows * (self.last - self.first + 1) }
    }

    /// Keep *value* at *row* and column *at*, or refuse it, or the span it makes past the bounds.
    fn keep(&mut self, row: u32, at: u32, value: Value<'a>) -> Result<(), Failure> {
        let (rows, first, last) =
            (self.rows.max(row as usize + 1), self.first.min(at as usize), self.last.max(at as usize));
        let columns = last - first + 1;
        let Bounds { cells, columns: most, bytes } = self.bounds;
        if columns > most || rows * columns > cells {
            let message = format!(
                "a sheet of the workbook spans {rows} rows by {columns} columns, past the {cells} cells and {most} \
                 columns a sheet is read to"
            );
            return Err(Failure::Refused(message, None));
        }
        if self.spanned + rows * columns > cells {
            // Each sheet's grid is built as it is read: a workbook's sheets read one by one (`every`) are held to the
            // cells an `.xls`'s are as it opens.
            let message =
                format!("the workbook's sheets span more than the {cells} cells its sheets are read to, in all");
            return Err(Failure::Refused(message, None));
        }
        if self.held >= cells {
            // A cell written over and over: more writings than the span holds cells.
            let message = format!("a sheet of the workbook writes more than the {cells} cells a sheet is read to");
            return Err(Failure::Refused(message, None));
        }
        if row >= EXCEL_ROWS || at >= EXCEL_COLUMNS {
            let message = format!(
                "the cell {} lies past Excel's sheet of 1048576 rows by 16384 columns, where no workbook holds one",
                address(row, at)
            );
            return Err(Failure::Refused(message, Some(row + 1)));
        }
        // A few cells far apart span a grid a read spends some 11 KB a column on beside its cells: some 170 MiB for a
        // workbook of 2 KB spanning 16,384 columns. A cell past Excel's sheet is refused first, as no workbook's.
        let wide = crate::csv::bound(bytes);
        if (rows + crate::csv::SHEET_COLUMN).saturating_mul(columns) > wide {
            let column = crate::csv::SHEET_COLUMN;
            let message = format!(
                "a sheet of the workbook spans {rows} rows by {columns} columns, past the {wide} cells a workbook of \
                 {bytes} bytes is read to, each column counted as {column} more"
            );
            return Err(Failure::Refused(message, None));
        }
        // A cell's text is held twice, in its column and its row's raw text, and a shared string, held once, is the text
        // of every cell naming it: counted before the cell is kept, so a sheet past the bound builds no grid of it.
        let text = self.text + 2 * value.text_len();
        let most = crate::csv::text_bound(bytes);
        if text > most {
            let message = format!(
                "the cell {} holds text past the {most} bytes the sheets of a workbook of {bytes} bytes are read to, \
                 each cell's counted twice (its row's raw text copies it)",
                address(row, at)
            );
            return Err(Failure::Refused(message, Some(row + 1)));
        }
        (self.rows, self.first, self.last, self.text) = (rows, first, last, text);
        self.held += 1;
        if self.columns.len() <= at as usize {
            self.columns.resize_with(at as usize + 1, || Column { cells: Vec::new(), ordered: true });
        }
        let column = &mut self.columns[at as usize];
        if column.cells.last().is_some_and(|&(above, _)| above >= row) {
            column.ordered = false;
        }
        column.cells.push((row, value));
        Ok(())
    }

    /// The value of a text cell, as written.
    fn text(text: Cow<'a, str>) -> Value<'a> {
        Value::Text(text)
    }

    /// The value of an error cell at *row* and *at*, *error* its text (`#N/A`): nothing where a word for none names it.
    fn error(&self, row: u32, at: u32, error: String) -> Result<Value<'a>, Failure> {
        if self.nulls.contains(&error) {
            return Ok(Value::Blank);
        }
        let message = format!(
            "the cell {} holds the error {error}, which is no value (a reader whose null_values names it reads it as \
             none): row {}",
            address(row, at),
            row + 1
        );
        Err(Failure::Refused(message, Some(row + 1)))
    }

    /// The value of a date or time cell at *row* and *at* of the serial day *serial*, as calamine reads its moment: the
    /// days from 1899-12-30 (1904-01-01 in a 1904 workbook), a day more before day 60, in milliseconds rounded. Day 60
    /// itself, 1900-02-29, is refused, as is a serial of no date.
    fn moment(&self, row: u32, at: u32, serial: f64) -> Result<Value<'a>, Failure> {
        let days = if self.is_1904 { serial + DAYS_1904 } else { serial };
        let days = if days >= 60.0 { days } else { days + 1.0 };
        let ms = (days * DAY_MS).round() - EPOCH_MS;
        if !(FIRST_MS..=LAST_MS).contains(&ms) {
            let mut written = String::new();
            number_text(serial, &mut ryu::Buffer::new(), &mut written);
            let message = format!("the cell {} is a date cell of no date: its serial is {written}", address(row, at));
            return Err(Failure::Refused(message, Some(row + 1)));
        }
        let ms = ms as i64;
        // calamine reads serial 60, Excel's 1900-02-29, as 1900-02-28, serial 59's day: a day no calendar has.
        if !self.is_1904 && ms.div_euclid(DAY) == DAY_60 && (serial * DAY_MS).round() as i64 / DAY == 60 {
            let message = format!("the cell {} is Excel's day 60, 1900-02-29, which no calendar has", address(row, at));
            return Err(Failure::Refused(message, Some(row + 1)));
        }
        Ok(Value::Moment(ms))
    }
}

/// Write *number* as a number cell's text: its shortest round-trip digits, every one of them (`0.1234567891234`). A
/// whole number is its whole digits (`2`, `100000000000000000000`); another is in plain notation (`0.00000015`) but
/// where it would write more than nine decimals of a number under `1e-5`, which is in scientific (`1.5e-10`).
pub fn number_text(number: f64, digits: &mut ryu::Buffer, out: &mut String) {
    out.clear();
    if number.is_nan() {
        out.push_str("NaN");
    } else if number.is_infinite() {
        out.push_str(if number > 0.0 { "inf" } else { "-inf" });
    } else if number.fract() == 0.0 {
        if number == 0.0 && number.is_sign_negative() {
            out.push_str("-0");
        } else if number.abs() < EXACT_INT {
            whole_text(number as i64, out);
        } else {
            write!(out, "{number:.0}").expect("a String takes a write"); // the double's whole value, exactly
        }
    } else {
        let written = digits.format_finite(number);
        let (negative, written) = written.strip_prefix('-').map_or((false, written), |rest| (true, rest));
        let (mantissa, exponent) =
            written.split_once('e').map_or((written, 0), |(m, e)| (m, e.parse::<i32>().expect("ryu's exponent")));
        let (whole, fraction) = mantissa.split_once('.').unwrap_or((mantissa, ""));
        // The significant digits, at most 17, on the stack: no allocation a number.
        let mut buffer = [0u8; 32];
        let mut count = 0;
        let mut leading = 0;
        for byte in whole.bytes().chain(fraction.bytes()) {
            if count == 0 && byte == b'0' {
                leading += 1;
            } else {
                buffer[count] = byte;
                count += 1;
            }
        }
        while count > 1 && buffer[count - 1] == b'0' {
            count -= 1;
        }
        let significant = std::str::from_utf8(&buffer[..count]).expect("digits");
        // The power of ten of the first significant digit, and the decimals plain notation writes.
        let power = whole.len() as i32 - 1 + exponent - leading;
        let decimals = count as i32 - 1 - power;
        if negative {
            out.push('-');
        }
        if decimals <= 9 || power >= -5 {
            if power >= 0 {
                let (before, after) = significant.split_at(power.unsigned_abs() as usize + 1);
                out.push_str(before);
                out.push('.');
                out.push_str(after);
            } else {
                out.push_str("0.");
                out.extend(std::iter::repeat_n('0', (-power - 1).unsigned_abs() as usize));
                out.push_str(significant);
            }
        } else {
            let (first, rest) = significant.split_at(1);
            out.push_str(first);
            if !rest.is_empty() {
                out.push('.');
                out.push_str(rest);
            }
            out.push_str("e-");
            whole_text(i64::from(-power), out);
        }
    }
}

/// Write the moment *ms* (Unix milliseconds, of a year from 1 to 9999) as its text: `YYYY-MM-DD HH:MM:SS`, and `.mmm`
/// where it has milliseconds, as calamine's moment is written.
fn moment_text(ms: i64, out: &mut String) {
    let (days, rest) = (ms.div_euclid(DAY), ms.rem_euclid(DAY));
    // Howard Hinnant's days_from_civil, reversed: the civil date of a count of days from 1970-01-01.
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1_460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    let (hour, minute, second, milli) = (rest / 3_600_000, rest / 60_000 % 60, rest / 1_000 % 60, rest % 1_000);
    // Digit by digit: a formatter's padding costs some ten times as much, on a column of dates.
    let mut text = *b"0000-00-00 00:00:00.000";
    for (at, value, width) in
        [(0, year, 4), (5, month, 2), (8, day, 2), (11, hour, 2), (14, minute, 2), (17, second, 2), (20, milli, 3)]
    {
        let mut value = value.unsigned_abs(); // each is past 0: a year from 1, a day's parts
        for place in (at..at + width).rev() {
            text[place] = b'0' + (value % 10) as u8;
            value /= 10;
        }
    }
    out.clear();
    out.push_str(std::str::from_utf8(&text[..if milli == 0 { 19 } else { 23 }]).expect("digits and punctuation"));
}

/// Write the whole number *number* (of 53 bits) as its digits.
fn whole_text(number: i64, out: &mut String) {
    let mut digits = [0u8; 20];
    let mut at = digits.len();
    let mut rest = number.unsigned_abs();
    loop {
        at -= 1;
        digits[at] = b'0' + (rest % 10) as u8;
        rest /= 10;
        if rest == 0 {
            break;
        }
    }
    if number < 0 {
        out.push('-');
    }
    out.push_str(std::str::from_utf8(&digits[at..]).expect("digits"));
}

/// An integer cell's number: an `.xls` RK integer, of 30 bits, which a double holds exactly.
#[expect(clippy::cast_precision_loss, reason = "an RK integer is of 30 bits, which a double holds exactly")]
fn integer(number: i64) -> f64 {
    number as f64
}

/// The grid of a sheet read: its cells, column after column from its first, each column's rows from row 1 to its last
/// (`cells`: each cell's `text`, `kind`, a byte, [`TEXT`] to [`MOMENT`], `float` and `moment`, one batch `columns`
/// times the rows long, so a column costs no arrays of its own), each row's text (`raw`: its cells holding a kind,
/// joined by tabs to the last), and the place of its first column on the sheet (`A` is 0).
pub struct Grid {
    pub cells: RecordBatch,
    pub raw: RecordBatch,
    pub first: u32,
    pub columns: usize,
}

/// Read the sheet *name* of *book* into its grid, within *bounds*, and add the cells it spans to *spanned*, the cells
/// its sheets read before span, which with it are held to `bounds.cells`, and the text it holds to *text*, theirs,
/// which with it is held to [`crate::csv::text_bound`] of `bounds.bytes`; *nulls* are the reader's words for none,
/// which an error cell may be.
pub fn read(
    book: &mut Book,
    name: &str,
    nulls: &[String],
    bounds: Bounds,
    spanned: &mut usize,
    text: &mut usize,
) -> Result<Grid, Failure> {
    match book {
        Book::Xlsx { book, opened, limits } => {
            xlsx::sheet(opened, name, *limits).map_err(|message| Failure::Refused(message, None))?;
            let is_1904 = book.has_1904_epoch();
            let mut reader = book.worksheet_cells_reader(name)?;
            let mut cells = Cells::new(nulls, is_1904, bounds, *spanned, *text);
            while let Some(cell) = reader.next_cell()? {
                let (row, at) = cell.get_position();
                let value = match cell.get_value() {
                    DataRef::Empty => continue,
                    DataRef::SharedString(text) => Cells::text(Cow::Borrowed(*text)),
                    DataRef::String(text) | DataRef::DateTimeIso(text) | DataRef::DurationIso(text) => {
                        Cells::text(Cow::Owned(text.clone()))
                    }
                    DataRef::Float(number) => Value::Number(*number),
                    DataRef::Int(number) => Value::Number(integer(*number)),
                    DataRef::Bool(value) => Value::Bool(*value),
                    DataRef::DateTime(moment) => cells.moment(row, at, moment.as_f64())?,
                    DataRef::Error(error) => cells.error(row, at, error.to_string())?,
                };
                cells.keep(row, at, value)?;
            }
            (*spanned, *text) = (*spanned + cells.span(), cells.text);
            Ok(cells.grid())
        }
        Book::Xls(book) => {
            let is_1904 = book.has_1904_epoch();
            let range = book.worksheet_range(name)?;
            let mut cells = Cells::new(nulls, is_1904, bounds, *spanned, *text);
            let (top, left) = range.start().unwrap_or((0, 0));
            for (row, at, data) in range.used_cells() {
                let (row, at) = (top + row as u32, left + at as u32);
                let value = match data {
                    Data::Empty => continue,
                    Data::String(text) | Data::DateTimeIso(text) | Data::DurationIso(text) => {
                        Cells::text(Cow::Borrowed(text))
                    }
                    Data::Float(number) => Value::Number(*number),
                    Data::Int(number) => Value::Number(integer(*number)),
                    Data::Bool(value) => Value::Bool(*value),
                    Data::DateTime(moment) => cells.moment(row, at, moment.as_f64())?,
                    Data::Error(error) => cells.error(row, at, error.to_string())?,
                };
                cells.keep(row, at, value)?;
            }
            (*spanned, *text) = (*spanned + cells.span(), cells.text);
            Ok(cells.grid())
        }
    }
}

impl Cells<'_> {
    /// The grid of the cells kept: each column from the first holding a cell, each of the rows to the last, one after
    /// another in the same four arrays. A column's own builders cost it up to 18 KB beside its cells: a string view
    /// builder takes a block of 16 KiB for its first text past 12 bytes.
    fn grid(mut self) -> Grid {
        let rows = self.rows;
        let (first, count) = if self.held == 0 { (0, 0) } else { (self.first, self.last - self.first + 1) };
        let cells = rows * count;
        let mut texts = StringViewBuilder::with_capacity(cells);
        let mut kinds = UInt8Builder::with_capacity(cells);
        let mut floats = Float64Builder::with_capacity(cells);
        let mut moments = TimestampMicrosecondBuilder::with_capacity(cells);
        let (mut digits, mut text) = (ryu::Buffer::new(), String::new());
        for at in first..first + count {
            let mut column = std::mem::take(self.columns.get_mut(at).unwrap_or(&mut Column::default()));
            if !column.ordered {
                // Stable, so each row's last writing is last; the rest of a row's writings go.
                column.cells.sort_by_key(|&(row, _)| row);
                let mut kept: Vec<(u32, Value<'_>)> = Vec::with_capacity(column.cells.len());
                for cell in column.cells {
                    if kept.last().is_some_and(|&(row, _)| row == cell.0) {
                        kept.pop();
                    }
                    kept.push(cell);
                }
                column.cells = kept;
            }
            let mut filled = 0;
            for (row, value) in column.cells {
                for _ in filled..row as usize {
                    texts.append_null();
                }
                kinds.append_nulls(row as usize - filled);
                floats.append_nulls(row as usize - filled);
                moments.append_nulls(row as usize - filled);
                let (kind, number, moment) = match value {
                    Value::Text(written) => {
                        // Spaces alone are no value a kind stores: the row's rules read the cell as empty.
                        let kind = if written.trim().is_empty() { None } else { Some(TEXT) };
                        texts.append_value(written);
                        (kind, None, None)
                    }
                    Value::Number(number) => {
                        number_text(number, &mut digits, &mut text);
                        texts.append_value(&text);
                        (Some(NUMBER), Some(number), None)
                    }
                    Value::Bool(value) => {
                        texts.append_value(if value { "true" } else { "false" });
                        (Some(BOOL), None, None)
                    }
                    Value::Moment(ms) => {
                        moment_text(ms, &mut text);
                        texts.append_value(&text);
                        (Some(MOMENT), None, Some(ms * 1_000))
                    }
                    Value::Blank => {
                        texts.append_null();
                        (None, None, None)
                    }
                };
                kinds.append_option(kind);
                floats.append_option(number);
                moments.append_option(moment);
                filled = row as usize + 1;
            }
            for _ in filled..rows {
                texts.append_null();
            }
            kinds.append_nulls(rows - filled);
            floats.append_nulls(rows - filled);
            moments.append_nulls(rows - filled);
        }
        let (texts, kinds) = (texts.finish(), kinds.finish());
        // A row's text, as its rules read it: a cell of no kind (spaces alone, or none) is empty.
        let mut raw = StringViewBuilder::with_capacity(rows);
        for row in 0..rows {
            text.clear();
            for cell in (row..cells).step_by(rows) {
                if kinds.is_valid(cell) {
                    text.push_str(texts.value(cell));
                }
                text.push('\t');
            }
            raw.append_value(text.trim_end_matches('\t'));
        }
        let moment = DataType::Timestamp(TimeUnit::Microsecond, None);
        let fields =
            [("text", DataType::Utf8View), ("kind", DataType::UInt8), ("float", DataType::Float64), ("moment", moment)];
        let fields: Vec<_> = fields.into_iter().map(|(name, dtype)| Field::new(name, dtype, true)).collect();
        let arrays: Vec<ArrayRef> =
            vec![Arc::new(texts), Arc::new(kinds), Arc::new(floats.finish()), Arc::new(moments.finish())];
        let raw: ArrayRef = Arc::new(raw.finish());
        Grid {
            cells: RecordBatch::try_new(Arc::new(Schema::new(fields)), arrays).expect("each array of its field's type"),
            raw: RecordBatch::try_new(
                Arc::new(Schema::new(vec![Field::new("raw", DataType::Utf8View, false)])),
                vec![raw],
            )
            .expect("an array of its field's type"),
            first: first as u32,
            columns: count,
        }
    }
}
