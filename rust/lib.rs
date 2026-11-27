//! flatread's native core, `flatread._native`: what a read spends its time on, held to the Python it replaced.
//!
//! A panic raises pyo3's `PanicException`, which a reader raises as `ReadError` (`flatread.core._panicked`).

mod csv;
mod stream;

use pyo3::create_exception;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;

use crate::csv::Refusal;
use crate::stream::Stream;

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
/// and `number` (its first line, from 1). Raises `SplitError` for a body `csv` refuses under *strict*, and
/// `ValueError` for a body not UTF-8 or a separator or quote that is not one character.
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
    let text = std::str::from_utf8(body.as_bytes())
        .map_err(|e| PyValueError::new_err(format!("the body is not UTF-8: {e}")))?;
    match py.detach(|| csv::split(text, separator, quote, strict)) {
        Ok(batch) => Ok(Stream::new(batch)),
        Err(Refusal::Expected { row }) => {
            let quote = quote.unwrap_or("\"");
            Err(SplitError::new_err((format!("'{separator}' expected after '{quote}'"), row, false)))
        }
        Err(Refusal::Cut { row }) => Err(SplitError::new_err(("unexpected end of data", row, true))),
    }
}

#[pymodule(name = "_native", gil_used = false)]
fn native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(split_csv, m)?)?;
    m.add_class::<Stream>()?;
    m.add("SplitError", m.py().get_type::<SplitError>())?;
    Ok(())
}
