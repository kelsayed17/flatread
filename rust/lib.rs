//! flatread's native core, `flatread._native`: what a read spends its time on, held to the Python it replaced.
//!
//! A panic raises pyo3's `PanicException`, which a reader raises as `ReadError` (`flatread.core._panicked`).

mod csv;
mod stream;
mod typing;

use pyo3::create_exception;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use std::sync::Arc;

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

/// The cells a table holds at which its columns are typed on a thread a core: a thread costs some 20 us.
const PARALLEL: usize = 50_000;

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
    let column = |at: usize| {
        batches.iter().map(|batch| typing::type_column(batch.column(at), &rules[at])).collect::<Option<Vec<_>>>()
    };
    let count = rules.len();
    let cells: usize = batches.iter().map(RecordBatch::num_rows).sum::<usize>() * count;
    let threads = std::thread::available_parallelism().map_or(1, usize::from).min(count);
    let typed = py.detach(|| {
        if threads > 1 && cells >= PARALLEL {
            // A thread a core, the columns dealt round them (none reads another's), so a table thousands of columns
            // wide asks the OS for no more threads than a narrow one.
            let mut typed: Vec<Option<Vec<ArrayRef>>> = vec![None; count];
            std::thread::scope(|scope| {
                let dealt: Vec<_> = (0..threads)
                    .map(|first| {
                        scope.spawn(move || {
                            (first..count).step_by(threads).map(|at| (at, column(at))).collect::<Vec<_>>()
                        })
                    })
                    .collect();
                for thread in dealt {
                    for (at, chunks) in thread.join().expect("a typing thread does not panic") {
                        typed[at] = chunks;
                    }
                }
            });
            typed
        } else {
            (0..count).map(column).collect::<Vec<_>>()
        }
    });
    let mut kept = Vec::new();
    let mut refused = Vec::new();
    for ((name, _, _), (chunks, rules)) in fields.iter().zip(typed.into_iter().zip(&rules)) {
        match chunks {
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
    let out = batches
        .iter()
        .enumerate()
        .map(|(at, batch)| {
            let columns = kept.iter().map(|(_, _, chunks)| Arc::clone(&chunks[at])).collect();
            let options = RecordBatchOptions::new().with_row_count(Some(batch.num_rows()));
            RecordBatch::try_new_with_options(Arc::clone(&schema), columns, &options)
                .map_err(|e| PyValueError::new_err(e.to_string()))
        })
        .collect::<PyResult<Vec<_>>>()?;
    Ok((Stream::new(out, schema), refused))
}

#[pymodule(name = "_native", gil_used = false)]
fn native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(split_csv, m)?)?;
    m.add_function(wrap_pyfunction!(type_plain, m)?)?;
    m.add_class::<Stream>()?;
    m.add("SplitError", m.py().get_type::<SplitError>())?;
    Ok(())
}
