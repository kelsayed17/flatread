//! Dates and times read from text by their strftime formats, as `flatread._columns._moment` read them in polars before
//! the native core, cell for cell.
//!
//! A cell must be exactly what its format writes for its value: polars parsed it, then refused it unless `strftime`
//! wrote it back as it stands. For the directives read here that is each number in its width (`%Y` four digits,
//! `%m`, `%d`, `%H`, `%M`, `%S` and `%y` two; `%-m`, `%-d`, `%-H`, `%-M` and `%-S` one or two, with no leading zero),
//! a month by its English name or abbreviation as written (`%B`, `%b`), and the format's literal text as it stands; a
//! day the month lacks, or a date's year 0, is no date. `%y` is 1969 to 2068, as `strptime` reads it. A date's format
//! with no day writes a period (a year, a quarter `%q`, a month), read as `flatread._columns._read_period` read it by
//! its pattern: its first day, or at its end its last. A cell takes the first format it is written in.
//! `tests/test_native.py` holds every format to polars.

use std::sync::Arc;

use arrow_array::builder::BooleanBuilder;
use arrow_array::cast::AsArray;
use arrow_array::iterator::ArrayIter;
use arrow_array::{
    Array, ArrayAccessor, ArrayRef, Date32Array, StringViewArray, Time64NanosecondArray, TimestampMicrosecondArray,
};
use arrow_schema::DataType;

/// What a column is read as.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Kind {
    Date,
    Datetime,
    Time,
}

/// What a directive writes.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Field {
    Year,
    ShortYear,
    Month,
    Quarter,
    Day,
    Hour,
    Minute,
    Second,
}

/// A piece of a format: its literal text, or a directive.
#[derive(Clone, Copy)]
enum Part<'f> {
    Literal(&'f str),
    /// A number of so many digits.
    Padded(Field, usize),
    /// A number of one digit or two, the first not 0.
    Unpadded(Field),
    /// A month by one of its names.
    Named(&'static [&'static str; 12]),
}

impl Part<'_> {
    fn field(self) -> Option<Field> {
        match self {
            Part::Literal(_) => None,
            Part::Padded(field, _) | Part::Unpadded(field) => Some(field),
            Part::Named(_) => Some(Field::Month),
        }
    }
}

/// A format, and whether it writes a period.
pub struct Format<'f> {
    parts: Vec<Part<'f>>,
    period: bool,
    /// Where every part has its width (no `%-d`, no month's name): each one's place, and the cell's whole length.
    laid_out: Option<(Vec<Step<'f>>, usize)>,
}

/// A part of a format whose every part has its width, at its place in the cell.
#[derive(Clone, Copy)]
enum Step<'f> {
    Literal(usize, &'f [u8]),
    Number(usize, usize, Field),
}

/// *parts* at their places, and the length of a cell they lay out; `None` where a part's width varies.
fn laid_out<'f>(parts: &[Part<'f>]) -> Option<(Vec<Step<'f>>, usize)> {
    let mut steps = Vec::with_capacity(parts.len());
    let mut at = 0;
    for &part in parts {
        match part {
            Part::Literal("") => continue,
            Part::Literal(text) => steps.push(Step::Literal(at, text.as_bytes())),
            Part::Padded(field, width) => steps.push(Step::Number(at, width, field)),
            Part::Unpadded(_) | Part::Named(_) => return None,
        }
        at += match part {
            Part::Literal(text) => text.len(),
            Part::Padded(_, width) => width,
            Part::Unpadded(_) | Part::Named(_) => 0,
        };
    }
    Some((steps, at))
}

/// Read *cell* by *steps* into *written*, a cell of *len* bytes: each literal in its place, each number's digits.
fn read_laid_out(steps: &[Step<'_>], len: usize, cell: &[u8], written: &mut Written) -> bool {
    if cell.len() != len {
        return false;
    }
    for &step in steps {
        match step {
            Step::Literal(at, text) => {
                if &cell[at..at + text.len()] != text {
                    return false;
                }
            }
            Step::Number(at, width, field) => {
                let mut value = 0;
                for &b in &cell[at..at + width] {
                    let digit = b.wrapping_sub(b'0');
                    if digit > 9 {
                        return false;
                    }
                    value = value * 10 + i64::from(digit);
                }
                if !written.set(field, value) {
                    return false;
                }
            }
        }
    }
    true
}

const MONTHS: [&str; 12] = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const FULL_MONTHS: [&str; 12] = [
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
];

impl<'f> Format<'f> {
    /// *parts*, a format's literal text and directives in turn (`re.split(r"(%-?.)", format)`), as a format of
    /// *kind*; `None` for a directive the core does not read there, or directives that write no one *kind*: a date
    /// writes its year, month and day once each (a period its year, and at most one month or quarter), a time its
    /// hour and minute, and a time of day on its date both or neither.
    pub fn new(parts: &'f [String], period: bool, kind: Kind) -> Option<Self> {
        let mut read = Vec::with_capacity(parts.len());
        for (at, part) in parts.iter().enumerate() {
            if at % 2 == 0 {
                if part.contains('%') {
                    return None;
                }
                read.push(Part::Literal(part));
                continue;
            }
            read.push(match (part.as_str(), period) {
                ("%Y", _) => Part::Padded(Field::Year, 4),
                ("%y", _) => Part::Padded(Field::ShortYear, 2),
                ("%m", _) => Part::Padded(Field::Month, 2),
                ("%-m", _) => Part::Unpadded(Field::Month),
                ("%b", _) => Part::Named(&MONTHS),
                ("%B", _) => Part::Named(&FULL_MONTHS),
                ("%q", true) => Part::Padded(Field::Quarter, 1),
                ("%%", false) => Part::Literal("%"),
                ("%d", false) => Part::Padded(Field::Day, 2),
                ("%-d", false) => Part::Unpadded(Field::Day),
                ("%H", false) => Part::Padded(Field::Hour, 2),
                ("%-H", false) => Part::Unpadded(Field::Hour),
                ("%M", false) => Part::Padded(Field::Minute, 2),
                ("%-M", false) => Part::Unpadded(Field::Minute),
                ("%S", false) => Part::Padded(Field::Second, 2),
                ("%-S", false) => Part::Unpadded(Field::Second),
                _ => return None,
            });
        }
        let count =
            |fields: &[Field]| read.iter().filter(|part| part.field().is_some_and(|f| fields.contains(&f))).count();
        let years = count(&[Field::Year, Field::ShortYear]);
        let months = count(&[Field::Month, Field::Quarter]);
        let days = count(&[Field::Day]);
        let (hours, minutes, seconds) = (count(&[Field::Hour]), count(&[Field::Minute]), count(&[Field::Second]));
        let clock = hours == 1 && minutes == 1 && seconds <= 1;
        let date = years == 1 && months == 1 && days == 1;
        let untimed = hours + minutes + seconds == 0;
        let one = match (period, kind) {
            (true, Kind::Date) => years == 1 && months <= 1,
            (true, _) => false,
            (false, Kind::Date) => date && untimed,
            (false, Kind::Datetime) => date && (untimed || clock),
            (false, Kind::Time) => years + months + days == 0 && clock,
        };
        one.then(|| Self { laid_out: laid_out(&read), parts: read, period })
    }
}

/// What a cell's directives wrote; a month, quarter or day of 0 is none written.
#[derive(Clone, Copy, Default)]
struct Written {
    year: i64,
    month: i64,
    quarter: i64,
    day: i64,
    hour: i64,
    minute: i64,
    second: i64,
}

impl Written {
    /// The number *field* writes: a two-digit year's last two digits.
    fn of(&self, field: Field) -> i64 {
        match field {
            Field::Year => self.year,
            Field::ShortYear => self.year.rem_euclid(100),
            Field::Month => self.month,
            Field::Quarter => self.quarter,
            Field::Day => self.day,
            Field::Hour => self.hour,
            Field::Minute => self.minute,
            Field::Second => self.second,
        }
    }

    /// Set *field* to *value*; false for a value no such directive writes (a 13th month, a 24th hour).
    fn set(&mut self, field: Field, value: i64) -> bool {
        match field {
            Field::Year => self.year = value,
            Field::ShortYear => self.year = if value >= 69 { 1900 + value } else { 2000 + value },
            Field::Month if (1..=12).contains(&value) => self.month = value,
            Field::Quarter if (1..=4).contains(&value) => self.quarter = value,
            Field::Day if (1..=31).contains(&value) => self.day = value,
            Field::Hour if value <= 23 => self.hour = value,
            Field::Minute if value <= 59 => self.minute = value,
            Field::Second if value <= 60 => self.second = value,
            _ => return false,
        }
        true
    }
}

/// The number *width* ASCII digits open *cell* with, and the rest of it.
fn digits(cell: &[u8], width: usize) -> Option<(i64, &[u8])> {
    let (number, rest) = cell.split_at_checked(width)?;
    let value = number.iter().try_fold(0, |value, &b| b.is_ascii_digit().then(|| value * 10 + i64::from(b - b'0')));
    value.map(|value| (value, rest))
}

/// The number of one to *most* ASCII digits that opens *cell*, as many as it holds, and the rest: as polars' chrono
/// reads a number of a format, whatever width `strftime` writes it in.
fn greedy(cell: &[u8], most: usize) -> Option<(i64, &[u8])> {
    match cell.iter().take(most).take_while(|b| b.is_ascii_digit()).count() {
        0 => None,
        held => digits(cell, held),
    }
}

/// Whether `strftime` writes *written* by *parts* as *cell* stands.
fn writes_back(parts: &[Part<'_>], written: &Written, mut cell: &[u8]) -> bool {
    for &part in parts {
        let mut number = [0u8; 4];
        let text: &[u8] = match part {
            Part::Literal(text) => text.as_bytes(),
            Part::Named(names) => match usize::try_from(written.month - 1) {
                Ok(at) if at < 12 => names[at].as_bytes(),
                _ => return false,
            },
            Part::Padded(field, _) | Part::Unpadded(field) => {
                let value = written.of(field);
                let width = match part {
                    Part::Padded(_, width) => width,
                    _ if value >= 10 => 2,
                    _ => 1,
                };
                let mut rest = value;
                for at in (0..width.min(4)).rev() {
                    number[at] = b'0' + u8::try_from(rest % 10).unwrap_or_default();
                    rest /= 10;
                }
                &number[..width.min(4)]
            }
        };
        match cell.strip_prefix(text) {
            Some(rest) => cell = rest,
            None => return false,
        }
    }
    cell.is_empty()
}

/// Read the whole of *cell* by *parts* into *written*, a *period*'s by its pattern; false where it is not written so.
fn read(parts: &[Part<'_>], mut cell: &[u8], written: &mut Written, period: bool) -> bool {
    for (at, &part) in parts.iter().enumerate() {
        let (field, value, rest) = match part {
            Part::Literal(text) => match cell.strip_prefix(text.as_bytes()) {
                Some(rest) => {
                    cell = rest;
                    continue;
                }
                None => return false,
            },
            Part::Padded(field, width) => match if period { digits(cell, width) } else { greedy(cell, width) } {
                Some((value, rest)) => (field, value, rest),
                None => return false,
            },
            // A period's pattern, `1[0-2]|[1-9]`, takes two digits where the rest of the cell then reads, else one;
            // polars' chrono takes two wherever two follow, `strftime` then refusing a cell it writes otherwise.
            Part::Unpadded(field) if !period => match greedy(cell, 2) {
                Some((value, rest)) => (field, value, rest),
                None => return false,
            },
            Part::Unpadded(field) => {
                if let Some((value @ 10..=99, rest)) = digits(cell, 2) {
                    let mut read_two = *written;
                    if read_two.set(field, value) && read(&parts[at + 1..], rest, &mut read_two, period) {
                        *written = read_two;
                        return true;
                    }
                }
                match digits(cell, 1) {
                    Some((value, rest)) => (field, value, rest),
                    None => return false,
                }
            }
            Part::Named(names) => {
                let found =
                    names.iter().zip(1..).find_map(|(name, n)| cell.strip_prefix(name.as_bytes()).map(|r| (n, r)));
                match found {
                    Some((value, rest)) => (Field::Month, value, rest),
                    None => return false,
                }
            }
        };
        if !written.set(field, value) {
            return false;
        }
        cell = rest;
    }
    cell.is_empty()
}

fn leap(year: i64) -> bool {
    year % 4 == 0 && (year % 100 != 0 || year % 400 == 0)
}

/// The last day of *year*'s *month*.
fn last_day(year: i64, month: i64) -> i64 {
    match month {
        2 if leap(year) => 29,
        2 => 28,
        4 | 6 | 9 | 11 => 30,
        _ => 31,
    }
}

/// The days from 1970-01-01 to the proleptic Gregorian *year*-*month*-*day* (Howard Hinnant's `days_from_civil`).
fn days(year: i64, month: i64, day: i64) -> i64 {
    let year = if month <= 2 { year - 1 } else { year };
    let era = year.div_euclid(400);
    let of_era = year.rem_euclid(400);
    let of_year = (153 * ((month + 9) % 12) + 2) / 5 + day - 1;
    era * 146_097 + of_era * 365 + of_era / 4 - of_era / 100 + of_year - 719_468
}

/// What a cell reads as by a format.
#[derive(Clone, Copy)]
enum Value {
    /// Its value: days for a date, microseconds for a time of day on its date, nanoseconds for a time.
    Moment(i64),
    /// None: it is not written in the format.
    None,
    /// A leap second, which polars reads its own way: the whole column is polars' to read.
    Leap,
}

fn value(format: &Format<'_>, kind: Kind, end: bool, cell: &str) -> Value {
    let mut written = Written::default();
    let read = match &format.laid_out {
        Some((steps, len)) => read_laid_out(steps, *len, cell.as_bytes(), &mut written),
        None => read(&format.parts, cell.as_bytes(), &mut written, format.period),
    };
    if !read {
        return Value::None;
    }
    if format.period {
        // A period's year is its four digits, `0000` too: the year 0, which no date of Python's is in.
        if !(1..=9999).contains(&written.year) {
            return Value::None;
        }
        let (first, months) = match (written.month, written.quarter) {
            (0, 0) => (1, 12),
            (0, quarter) => ((quarter - 1) * 3 + 1, 3),
            (month, _) => (month, 1),
        };
        let last = first + months - 1;
        let (month, day) = if end { (last, last_day(written.year, last)) } else { (first, 1) };
        return Value::Moment(days(written.year, month, day));
    }
    if written.second == 60 {
        return Value::Leap;
    }
    if kind != Kind::Time && (written.year < 1 || written.day > last_day(written.year, written.month)) {
        return Value::None;
    }
    // A format of names or numbers of no one width: polars read it greedily, then refused it unless `strftime` wrote
    // it back as the cell stands. One whose every part has its width reads by it, which comes to the same.
    if format.laid_out.is_none() && !writes_back(&format.parts, &written, cell.as_bytes()) {
        return Value::None;
    }
    let time = (written.hour * 60 + written.minute) * 60 + written.second;
    if kind == Kind::Time {
        return Value::Moment(time * 1_000_000_000);
    }
    let date = days(written.year, written.month, written.day);
    Value::Moment(if kind == Kind::Date { date } else { date * 86_400_000_000 + time * 1_000_000 })
}

/// How a column's cells are read.
pub struct Reading<'f> {
    pub formats: Vec<Format<'f>>,
    pub kind: Kind,
    /// A period read as its last day.
    pub end: bool,
    /// Where the cells are a text table's as written, the file's words for no value: a cell empty, of whitespace
    /// alone or one of them holds none, as the engine blanks a date field's cells (`rust/typing.rs`'s rule).
    pub nulls: Option<Vec<String>>,
}

impl Reading<'_> {
    /// The value of *cell*, a cell holding one: by the first format it is written in.
    fn value(&self, cell: &str) -> Value {
        for format in &self.formats {
            match value(format, self.kind, self.end, cell) {
                Value::None => {}
                read => return read,
            }
        }
        Value::None
    }

    fn blank(&self, cell: &str) -> bool {
        self.nulls.as_ref().is_some_and(|nulls| cell.trim().is_empty() || nulls.iter().any(|word| word == cell))
    }
}

/// *cells*, a column of any Arrow string type, read by *reading*: the values (a cell no format reads null) and whether
/// each cell is one no format reads; `None` for a column of another type, or one holding a leap second.
pub fn read_column(cells: &dyn Array, reading: &Reading<'_>) -> Option<[ArrayRef; 2]> {
    match cells.data_type() {
        DataType::Utf8View => read_cells(cells.as_string_view(), reading),
        DataType::Utf8 => read_cells(cells.as_string::<i32>(), reading),
        DataType::LargeUtf8 => read_cells(cells.as_string::<i64>(), reading),
        DataType::Null => read_cells(&StringViewArray::new_null(cells.len()), reading),
        _ => None,
    }
}

fn read_cells<'a, A: ArrayAccessor<Item = &'a str> + Copy>(cells: A, reading: &Reading<'_>) -> Option<[ArrayRef; 2]> {
    let mut values = Vec::with_capacity(cells.len());
    let mut wrong = BooleanBuilder::with_capacity(cells.len());
    // The cell before and its value: a long table's record, or a sorted column, repeats its cells row after row.
    let mut last: Option<(&str, Value)> = None;
    for cell in ArrayIter::new(cells) {
        let cell = cell.filter(|cell| !reading.blank(cell));
        let read = match (cell, last) {
            (None, _) => None,
            (Some(cell), Some((before, read))) if cell == before => Some(read),
            (Some(cell), _) => {
                let read = reading.value(cell);
                last = Some((cell, read));
                Some(read)
            }
        };
        let moment = match read {
            Some(Value::Leap) => return None,
            Some(Value::Moment(moment)) => Some(moment),
            _ => None,
        };
        wrong.append_value(cell.is_some() && moment.is_none());
        values.push(moment);
    }
    let values: ArrayRef = match reading.kind {
        Kind::Date => Arc::new(Date32Array::from_iter(values.into_iter().map(|day| day.map(|day| day as i32)))),
        Kind::Datetime => Arc::new(TimestampMicrosecondArray::from_iter(values)),
        Kind::Time => Arc::new(Time64NanosecondArray::from_iter(values)),
    };
    Some([values, Arc::new(wrong.finish())])
}
