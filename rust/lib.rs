//! flatread's native core, `flatread._native`: what a read spends its time on, held to the Python it replaced.
//!
//! A panic raises pyo3's `PanicException`, which a reader raises as `ReadError` (`flatread._reader._unpanicked`).

mod csv;
mod fixed;
mod moments;
mod sdmx;
mod sheet;
mod stream;
mod typing;
mod xls;
mod xlsx;
mod xml;

use pyo3::create_exception;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

use arrow_array::{ArrayRef, RecordBatch, RecordBatchOptions};
use arrow_schema::{DataType, Field, Schema};
use pyo3::types::PyBytes;

use crate::csv::Refusal;
use crate::sheet::Failure;
use crate::stream::Stream;
use crate::typing::{Rules, Scalar};

create_exception!(
    _native,
    SplitError,
    PyValueError,
    "A body `csv` refuses: args are the message, the first line of the row refused (from 1), and why: `cut` inside a \
     quoted cell, `misquoted`, `unclosed` by its closing separator, or `wide`, a row widening the grid past the body's \
     bound; or `long`, a body past 4 GiB, its row `None`."
);

create_exception!(
    _native,
    SheetError,
    PyValueError,
    "A sheet's cell no reading takes, or a span past the bounds a sheet is read to: args are the message, and the \
     cell's row (from 1), or `None`."
);

/// A workbook open in calamine (`rust/sheet.rs`), read a sheet at a time: an `.xlsx`, or an `.xls` (BIFF5 or BIFF8),
/// beside the cells the sheets read of it span.
#[pyclass(module = "flatread._native", frozen)]
struct Workbook(std::sync::Mutex<(sheet::Book, usize, usize)>, usize);

#[pymethods]
impl Workbook {
    /// Open *body*, an `.xlsx` (a zip, by its first bytes) or an `.xls`; raise `ValueError`, calamine's message, for
    /// a body that is neither. Each part calamine reads of an `.xlsx` inflates to at most *inflated* bytes, and its
    /// shared strings number at most *strings*, or it raises `SheetError` (`rust/xlsx.rs`).
    #[new]
    fn new(py: Python<'_>, body: &Bound<'_, PyBytes>, strings: usize, inflated: u64) -> PyResult<Self> {
        let body: Arc<[u8]> = Arc::from(body.as_bytes()); // the one copy of it the workbook keeps
        let bytes = body.len();
        let book = py.detach(|| sheet::open(body, xlsx::Limits { inflated, strings })).map_err(raised)?;
        Ok(Self(std::sync::Mutex::new((book, 0, 0)), bytes))
    }

    /// The workbook's sheets' names, in order.
    #[getter]
    fn sheet_names(&self) -> PyResult<Vec<String>> {
        let book = self.0.lock().map_err(|e| PyValueError::new_err(e.to_string()))?;
        Ok(book.0.sheet_names())
    }

    /// Read the sheet *name*: its cells, an Arrow stream of their `text`, `kind` (a byte, its kind's place among text,
    /// number, bool and moment), `float` and `moment`, its columns' one after another, each its rows'; each row's text
    /// (`raw`, its cells holding a kind joined by tabs to the last), a stream; the place of its first column on the sheet
    /// (`A` is 0); and its columns. *nulls* are the reader's words for none, which an error cell may be; a sheet holds
    /// at most *cells* cells, its rows by its columns, and *columns* columns, its rows, each column counted as
    /// `SHEET_COLUMN_CELLS` more, at most 4 cells a byte of the workbook (2^20 for less: a CSV's bound, `csv::bound`),
    /// and the sheets read of the workbook *cells* cells in all, and their text, each cell's counted twice, at most
    /// `TEXT_A_BYTE` bytes a byte of the workbook (`FEWEST_TEXT` for less). Raises `SheetError` for a cell no reading
    /// takes or a span or text past those bounds, and `ValueError`, calamine's message, for a sheet that will not load.
    fn read(
        &self,
        py: Python<'_>,
        name: &str,
        nulls: Vec<String>,
        cells: usize,
        columns: usize,
    ) -> PyResult<(Stream, Stream, u32, usize)> {
        let bounds = sheet::Bounds { cells, columns, bytes: self.1 };
        let read = py
            .detach(|| {
                let (book, spanned, text) = &mut *self.0.lock()?;
                sheet::read(book, name, &nulls, bounds, spanned, text)
            })
            .map_err(raised)?;
        let [cells, raw] = [read.cells, read.raw].map(|batch| {
            let schema = batch.schema();
            Stream::new(vec![batch], schema)
        });
        Ok((cells, raw, read.first, read.columns))
    }
}

/// Why the `.xls` *body* is refused before calamine opens it, or `None` to open it (`rust/xls.rs`): calamine builds
/// every sheet as it opens the workbook, so each sheet's span is held to *cells* cells and *columns* columns, the
/// sheets to *cells* cells in all, and the text their shared strings and shared formulas make to 256 bytes a byte.
#[pyfunction]
fn check_xls(py: Python<'_>, body: &[u8], cells: usize, columns: usize) -> Option<String> {
    py.detach(|| xls::check(body, sheet::Bounds { cells, columns, bytes: body.len() }).err())
}

/// A sheet's or a workbook's refusal as `SheetError`, its message and its row; calamine's own error as `ValueError`.
fn raised(failure: Failure) -> PyErr {
    match failure {
        Failure::Refused(message, row) => SheetError::new_err((message, row)),
        Failure::Calamine(message) => PyValueError::new_err(message),
    }
}

/// Split *body*, UTF-8 text, into its rows of cells as `csv.reader` reads its lines split at LF.
///
/// Returns an Arrow stream of a batch a piece the body is split in (`rust/csv.rs`), each the cell columns `0`, `1`, ...
/// (an empty cell null, a row narrower than the widest padded with nulls), then `width` (each row's cells, a blank
/// line's 1), `raw` (its text, less its line break) and `number` (its first line, from 1). A body of 1 MiB or more is
/// split in a piece a core; *piece*, a test's, cuts every body in pieces of that many bytes or more. *closing* is a
/// separator closing the lines, past their last cell, whose empty cell is no cell: `always` (every line's, refusing a
/// row without it or a quoted cell spanning lines), `sometimes` (a row's where its line ends with it), or `None`.
/// Raises `SplitError` for a body `csv` refuses under *strict*, or *closing* refuses, a body whose grid, its rows
/// padded to the widest, would pass its bound (`csv::bound`), or one past 4 GiB, `UnicodeDecodeError` for a body not
/// UTF-8 (as `bytes.decode` raises it), and `ValueError` for a separator or quote that is not one character, or another
/// *closing*.
#[pyfunction]
#[pyo3(signature = (body, separator, quote, strict, closing = None, *, piece = None))]
fn split_csv(
    py: Python<'_>,
    body: &Bound<'_, PyBytes>,
    separator: &str,
    quote: Option<&str>,
    strict: bool,
    closing: Option<&str>,
    piece: Option<usize>,
) -> PyResult<Stream> {
    if separator.chars().count() != 1 || quote.is_some_and(|q| q.chars().count() != 1) {
        return Err(PyValueError::new_err("the separator and the quote are each one character"));
    }
    if piece == Some(0) {
        return Err(PyValueError::new_err("a piece holds a byte or more"));
    }
    let closing = match closing {
        None => csv::Closing::Never,
        Some("always") => csv::Closing::Always,
        Some("sometimes") => csv::Closing::Sometimes,
        Some(other) => {
            return Err(PyValueError::new_err(format!("a closing separator is always or sometimes, not {other}")));
        }
    };
    let bytes = body.as_bytes();
    if u32::try_from(bytes.len()).is_err() {
        // A view reaches its cell's text at a 32-bit offset: refused before the UTF-8 check reads the body.
        let message = format!("the body is {} bytes, past the {} (4 GiB) a body is split to", bytes.len(), u32::MAX);
        return Err(SplitError::new_err((message, None::<i64>, "long")));
    }
    let Ok(text) = std::str::from_utf8(bytes) else {
        // Python's own decoder raises the error, naming the byte as `bytes.decode` names it.
        body.call_method1("decode", ("utf-8",))?;
        return Err(PyValueError::new_err("the body is not UTF-8"));
    };
    match py.detach(|| csv::split(text, separator, quote, strict, closing, piece)) {
        Ok(batches) => {
            let schema = batches[0].schema();
            Ok(Stream::new(batches, schema))
        }
        Err(Refusal::Expected { row }) => {
            let quote = quote.unwrap_or("\"");
            Err(SplitError::new_err((format!("'{separator}' expected after '{quote}'"), row, "misquoted")))
        }
        Err(Refusal::Cut { row }) => Err(SplitError::new_err(("unexpected end of data", row, "cut"))),
        Err(Refusal::Unclosed { row }) => {
            Err(SplitError::new_err(("does not end with its closing separator", row, "unclosed")))
        }
        Err(Refusal::Wide { row }) => {
            let (bytes, cells) = (text.len(), csv::bound(text.len()));
            let message = format!("widens the grid past the {cells} cells a body of {bytes} bytes is split into");
            Err(SplitError::new_err((message, row, "wide")))
        }
    }
}

/// The cells a table holds at which its pieces are worked on a thread a core: a thread costs some 20 us.
const PARALLEL: usize = 50_000;

/// The rows of a piece: a thread works on one piece of one column at a time, so a tall table of a few columns (a long
/// table's) takes as many threads as a wide one.
const PIECE: usize = 1 << 14;

/// A date or time costs some four plain cells to read: its pieces are a quarter as tall, and a quarter as many of its
/// cells repay the threads.
const MOMENT: usize = 4;

/// *batches* cut into pieces of at most [`PIECE`] rows, each a view of its batch (no cell is copied); a batch of no
/// rows is one piece of none.
fn pieces(batches: &[RecordBatch]) -> Vec<RecordBatch> {
    pieces_of(batches, PIECE)
}

/// *batches* cut into pieces of at most *rows* rows, as [`pieces`] cuts them.
fn pieces_of(batches: &[RecordBatch], rows: usize) -> Vec<RecordBatch> {
    batches
        .iter()
        .flat_map(|batch| {
            let held = batch.num_rows();
            (0..held.max(1)).step_by(rows).map(move |start| batch.slice(start, rows.min(held - start)))
        })
        .collect()
}

/// The threads the machine runs at once.
fn cores() -> usize {
    std::thread::available_parallelism().map_or(1, usize::from)
}

/// *work* done on each of `0..units`, in order: on a thread a core where the table holds *cells* enough, each thread
/// taking the next unit left as it finishes one, so no thread waits on another's slow column.
fn parallel<T: Send>(units: usize, cells: usize, work: impl Fn(usize) -> T + Sync) -> Vec<T> {
    let threads = cores().min(units);
    if threads < 2 || cells < PARALLEL {
        return (0..units).map(work).collect();
    }
    let next = AtomicUsize::new(0);
    let mut done: Vec<Option<T>> = std::iter::repeat_with(|| None).take(units).collect();
    std::thread::scope(|scope| {
        let workers: Vec<_> = (0..threads)
            .map(|_| {
                scope.spawn(|| {
                    let mut done = Vec::new();
                    loop {
                        let unit = next.fetch_add(1, Ordering::Relaxed);
                        if unit >= units {
                            return done;
                        }
                        done.push((unit, work(unit)));
                    }
                })
            })
            .collect();
        for worker in workers {
            for (unit, result) in worker.join().expect("a worker thread does not panic") {
                done[unit] = Some(result);
            }
        }
    });
    done.into_iter().map(|result| result.expect("every unit is worked on")).collect()
}

/// Type each text column of *frame* (a polars `DataFrame`) as its field in *fields*, by position: the field's name,
/// its scalar (`str`, `int`, `float` or `bool`) and whether it keeps its cells as written; `null_values` are the
/// file's words for no value, and *exact* whether its format writes each cell exactly (`rust/typing.rs`).
///
/// Returns the typed columns, each named by its field, as an Arrow stream, and the names of the fields refused: a
/// column holding a cell its field does not read, which the engine reads again to name the cell.
#[pyfunction]
fn type_plain(
    py: Python<'_>,
    frame: &Bound<'_, PyAny>,
    fields: Vec<(String, String, bool)>,
    null_values: Vec<String>,
    exact: bool,
) -> PyResult<(Stream, Vec<String>)> {
    let (batches, schema) = stream::import(frame)?;
    if schema.fields().len() != fields.len() {
        return Err(PyValueError::new_err("one field for each of the frame's columns"));
    }
    let rules = fields
        .iter()
        .map(|(name, scalar, as_written)| {
            let scalar = match scalar.as_str() {
                "str" => Scalar::Text,
                "int" => Scalar::Whole,
                "float" => Scalar::Number,
                "bool" => Scalar::Boolean,
                other => {
                    return Err(PyValueError::new_err(format!("the field {name}'s scalar {other} is no plain one")));
                }
            };
            Ok(Rules { scalar, nulls: &null_values, exact, as_written: *as_written })
        })
        .collect::<PyResult<Vec<_>>>()?;
    let count = rules.len();
    // A table of fewer columns than threads (a long table's few tall ones) is cut in pieces of rows, so it takes every
    // thread; a wider one keeps each thread busy a column whole, each column one chunk, as read.
    let pieces = if count < cores() { pieces(&batches) } else { batches.clone() };
    let cells: usize = batches.iter().map(RecordBatch::num_rows).sum::<usize>() * count;
    // A unit is one column of one piece, the piece's columns in turn: none reads another's, and a table thousands of
    // columns wide asks the OS for no more threads than a narrow one. A column refused in one piece is typed no
    // further: the engine reads it again, to name the cell.
    let refused: Vec<AtomicBool> = (0..count).map(|_| AtomicBool::new(false)).collect();
    let typed = py.detach(|| {
        parallel(pieces.len() * count, cells, |unit| {
            let at = unit % count;
            if refused[at].load(Ordering::Relaxed) {
                return None;
            }
            let typed = typing::type_column(pieces[unit / count].column(at), &rules[at]);
            if typed.is_none() {
                refused[at].store(true, Ordering::Relaxed);
            }
            typed
        })
    });
    let mut columns: Vec<Vec<Option<ArrayRef>>> = vec![Vec::with_capacity(pieces.len()); count];
    for (unit, typed) in typed.into_iter().enumerate() {
        columns[unit % count].push(typed);
    }
    let mut kept = Vec::new();
    let mut refused = Vec::new();
    for ((name, _, _), (typed, rules)) in fields.iter().zip(columns.into_iter().zip(&rules)) {
        match typed.into_iter().collect::<Option<Vec<_>>>() {
            Some(chunks) => kept.push((name, rules.scalar, chunks)),
            None => refused.push(name.clone()),
        }
    }
    let schema = Arc::new(Schema::new(
        kept.iter()
            .map(|(name, scalar, _)| {
                let dtype = match scalar {
                    Scalar::Text => DataType::Utf8View,
                    Scalar::Whole => DataType::Int64,
                    Scalar::Number => DataType::Float64,
                    Scalar::Boolean => DataType::Boolean,
                };
                Field::new(name.as_str(), dtype, true)
            })
            .collect::<Vec<_>>(),
    ));
    let out = pieces
        .iter()
        .enumerate()
        .map(|(at, piece)| {
            let columns = kept.iter().map(|(_, _, chunks)| Arc::clone(&chunks[at])).collect();
            let options = RecordBatchOptions::new().with_row_count(Some(piece.num_rows()));
            RecordBatch::try_new_with_options(Arc::clone(&schema), columns, &options)
                .map_err(|e| PyValueError::new_err(e.to_string()))
        })
        .collect::<PyResult<Vec<_>>>()?;
    Ok((Stream::new(out, schema), refused))
}

/// Cut each line of *frame*'s one text column (a polars `DataFrame`) at *spans*, each the `(start, end)` of its
/// characters, in order and apart (`rust/fixed.rs`).
///
/// Returns the cell columns `0`, `1`, ... (a line not laid out null in each) and `width` (the spans' count on a line
/// laid out, 0 on any other) as an Arrow stream. Raises `ValueError` for spans out of order or empty, or a frame that
/// is not one text column.
#[pyfunction]
fn split_fixed(py: Python<'_>, frame: &Bound<'_, PyAny>, spans: Vec<(usize, usize)>) -> PyResult<Stream> {
    let (batches, schema) = stream::import(frame)?;
    if schema.fields().len() != 1 {
        return Err(PyValueError::new_err("one column of lines"));
    }
    let ends = std::iter::once(0).chain(spans.iter().map(|&(_, end)| end));
    if spans.is_empty() || spans.iter().zip(ends).any(|(&(start, end), last)| start < last || end <= start) {
        return Err(PyValueError::new_err("the spans are one or more, in order, each after the last, none empty"));
    }
    let pieces = pieces(&batches);
    let cells = batches.iter().map(RecordBatch::num_rows).sum::<usize>() * spans.len();
    let cut = py.detach(|| parallel(pieces.len(), cells, |at| fixed::cut(pieces[at].column(0), &spans)));
    let mut fields: Vec<_> = (0..spans.len()).map(|at| Field::new(at.to_string(), DataType::Utf8View, true)).collect();
    fields.push(Field::new("width", DataType::Int64, false));
    let schema = Arc::new(Schema::new(fields));
    let out = cut
        .into_iter()
        .map(|columns| {
            let columns = columns.ok_or_else(|| PyValueError::new_err("one column of lines, as text"))?;
            RecordBatch::try_new(Arc::clone(&schema), columns).map_err(|e| PyValueError::new_err(e.to_string()))
        })
        .collect::<PyResult<Vec<_>>>()?;
    Ok(Stream::new(out, schema))
}

/// The kind of moment *kind* names, and the Arrow type its values are.
fn moment_kind(kind: &str) -> PyResult<(moments::Kind, DataType)> {
    match kind {
        "date" => Ok((moments::Kind::Date, DataType::Date32)),
        "datetime" => Ok((moments::Kind::Datetime, DataType::Timestamp(arrow_schema::TimeUnit::Microsecond, None))),
        "time" => Ok((moments::Kind::Time, DataType::Time64(arrow_schema::TimeUnit::Nanosecond))),
        other => Err(PyValueError::new_err(format!("a moment is a date, a datetime or a time, not {other}"))),
    }
}

/// *formats* as the core reads them, or `None` where it reads one of them in no way.
fn moment_formats(formats: &[(Vec<String>, bool)], kind: moments::Kind) -> Option<Vec<moments::Format<'_>>> {
    formats.iter().map(|(parts, period)| moments::Format::new(parts, *period, kind)).collect()
}

/// Whether [`read_moments`] reads moments of *kind* by *formats*, whatever the cells: no leap second among them.
#[pyfunction]
fn reads_moments(formats: Vec<(Vec<String>, bool)>, kind: &str) -> PyResult<bool> {
    Ok(moment_formats(&formats, moment_kind(kind)?.0).is_some())
}

/// Read *frame*'s one text column (a polars `DataFrame`) as dates or times by *formats* (`rust/moments.rs`): each a
/// format's literal text and directives in turn (`re.split(r"(%-?.)", format)`) and whether it writes a period. *kind*
/// is `date`, `datetime` (naive, in microseconds) or `time`, and *end* whether a period is read as its last day.
/// *nulls*, where given, are the file's words for no value: the cells are a text table's as written, and one blank
/// or one of them holds none.
///
/// Returns `value` (a cell no format reads null) and `wrong` (whether a cell is one no format reads) as an Arrow stream;
/// or `None` where polars must read the column: a format of a directive the core does not read, or a leap second.
#[pyfunction]
#[pyo3(signature = (frame, formats, kind, end, nulls = None))]
fn read_moments(
    py: Python<'_>,
    frame: &Bound<'_, PyAny>,
    formats: Vec<(Vec<String>, bool)>,
    kind: &str,
    end: bool,
    nulls: Option<Vec<String>>,
) -> PyResult<Option<Stream>> {
    let (batches, schema) = stream::import(frame)?;
    if schema.fields().len() != 1 {
        return Err(PyValueError::new_err("one column of cells"));
    }
    let (kind, dtype) = moment_kind(kind)?;
    let Some(formats) = moment_formats(&formats, kind) else {
        return Ok(None);
    };
    let pieces = pieces_of(&batches, PIECE / MOMENT);
    let cells = batches.iter().map(RecordBatch::num_rows).sum::<usize>() * MOMENT;
    let reading = moments::Reading { formats, kind, end, nulls };
    let read = py.detach(|| parallel(pieces.len(), cells, |at| moments::read_column(pieces[at].column(0), &reading)));
    let Some(read) = read.into_iter().collect::<Option<Vec<_>>>() else {
        return Ok(None);
    };
    let schema =
        Arc::new(Schema::new(vec![Field::new("value", dtype, true), Field::new("wrong", DataType::Boolean, false)]));
    let out = read
        .into_iter()
        .map(|columns| {
            RecordBatch::try_new(Arc::clone(&schema), columns.to_vec())
                .map_err(|e| PyValueError::new_err(e.to_string()))
        })
        .collect::<PyResult<Vec<_>>>()?;
    Ok(Some(Stream::new(out, schema)))
}

#[pymodule(name = "_native", gil_used = false)]
fn native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(split_csv, m)?)?;
    m.add_function(wrap_pyfunction!(read_moments, m)?)?;
    m.add_function(wrap_pyfunction!(check_xls, m)?)?;
    m.add_function(wrap_pyfunction!(reads_moments, m)?)?;
    m.add_function(wrap_pyfunction!(split_fixed, m)?)?;
    m.add_function(wrap_pyfunction!(type_plain, m)?)?;
    m.add_class::<Stream>()?;
    m.add_class::<Workbook>()?;
    m.add("SheetError", m.py().get_type::<SheetError>())?;
    m.add("SplitError", m.py().get_type::<SplitError>())?;
    // The bound a body is split to (`csv::bound`), which a finder spending more on a column holds its grid to too.
    m.add("CELLS_A_BYTE", csv::CELLS_A_BYTE)?;
    m.add("FEWEST_CELLS", csv::FEWEST_CELLS)?;
    m.add("COLUMN_CELLS", csv::COLUMN)?;
    m.add("CUT_COLUMN_CELLS", csv::CUT_COLUMN)?;
    m.add("NOTED_COLUMN_CELLS", csv::NOTED_COLUMN)?;
    m.add("SHEET_COLUMN_CELLS", csv::SHEET_COLUMN)?;
    // The text a workbook's sheets hold (`csv::text_bound`), each cell's counted twice.
    m.add("TEXT_A_BYTE", csv::TEXT_A_BYTE)?;
    m.add("FEWEST_TEXT", csv::FEWEST_TEXT)?;
    sdmx::register(m)?;
    Ok(())
}
