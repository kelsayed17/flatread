//! flatread's native core, `flatread._native`: what a read spends its time on, held to the Python it replaced.
//!
//! A panic raises pyo3's `PanicException`, which a reader raises as `ReadError` (`flatread.core._panicked`).

mod csv;
mod fixed;
mod stream;
mod typing;

use pyo3::create_exception;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

use arrow_array::{ArrayRef, RecordBatch, RecordBatchOptions};
use arrow_schema::{DataType, Field, Schema};
use pyo3::types::PyBytes;

use crate::csv::Refusal;
use crate::stream::Stream;
use crate::typing::{Rules, Scalar};

create_exception!(
    _native,
    SplitError,
    PyValueError,
    "A body `csv` refuses: args are the message, the row (from 1) and whether it was cut inside a quoted cell."
);

/// Split *body*, UTF-8 text, into its rows of cells as `csv.reader` reads its lines split at LF.
///
/// Returns an Arrow stream of one batch: the cell columns `0`, `1`, ... (an empty cell null, a row narrower than the
/// widest padded with nulls), then `width` (each row's cells, a blank line's 1), `raw` (its text, less its line break)
/// and `number` (its first line, from 1). Raises `SplitError` for a body `csv` refuses under *strict*,
/// `UnicodeDecodeError` for a body not UTF-8 (as `bytes.decode` raises it), and `ValueError` for a separator or quote
/// that is not one character.
#[pyfunction]
fn split_csv(
    py: Python<'_>,
    body: &Bound<'_, PyBytes>,
    separator: &str,
    quote: Option<&str>,
    strict: bool,
) -> PyResult<Stream> {
    if separator.chars().count() != 1 || quote.is_some_and(|q| q.chars().count() != 1) {
        return Err(PyValueError::new_err("the separator and the quote are each one character"));
    }
    let Ok(text) = std::str::from_utf8(body.as_bytes()) else {
        // Python's own decoder raises the error, naming the byte as `bytes.decode` names it.
        body.call_method1("decode", ("utf-8",))?;
        return Err(PyValueError::new_err("the body is not UTF-8"));
    };
    match py.detach(|| csv::split(text, separator, quote, strict)) {
        Ok(batch) => {
            let schema = batch.schema();
            Ok(Stream::new(vec![batch], schema))
        }
        Err(Refusal::Expected { row }) => {
            let quote = quote.unwrap_or("\"");
            Err(SplitError::new_err((format!("'{separator}' expected after '{quote}'"), row, false)))
        }
        Err(Refusal::Cut { row }) => Err(SplitError::new_err(("unexpected end of data", row, true))),
    }
}

/// The cells a table holds at which its pieces are worked on a thread a core: a thread costs some 20 us.
const PARALLEL: usize = 50_000;

/// The rows of a piece: a thread works on one piece of one column at a time, so a tall table of a few columns (a long
/// table's) takes as many threads as a wide one.
const PIECE: usize = 1 << 14;

/// *batches* cut into pieces of at most [`PIECE`] rows, each a view of its batch (no cell is copied); a batch of no
/// rows is one piece of none.
fn pieces(batches: &[RecordBatch]) -> Vec<RecordBatch> {
    batches
        .iter()
        .flat_map(|batch| {
            let rows = batch.num_rows();
            (0..rows.max(1)).step_by(PIECE).map(move |start| batch.slice(start, PIECE.min(rows - start)))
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

#[pymodule(name = "_native", gil_used = false)]
fn native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(split_csv, m)?)?;
    m.add_function(wrap_pyfunction!(split_fixed, m)?)?;
    m.add_function(wrap_pyfunction!(type_plain, m)?)?;
    m.add_class::<Stream>()?;
    m.add("SplitError", m.py().get_type::<SplitError>())?;
    Ok(())
}
