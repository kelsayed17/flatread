//! Record batches across the Arrow `PyCapsule` interface, with no copy and no polars crate: [`Stream`] hands batches
//! to polars (`pl.DataFrame(stream)`), [`import`] takes a frame's batches from it.

use std::sync::Arc;

use arrow_array::ffi_stream::{ArrayStreamReader, FFI_ArrowArrayStream};
use arrow_array::{Array, ArrayRef, RecordBatch, RecordBatchIterator, RecordBatchOptions};
use arrow_schema::{Schema, SchemaRef};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyCapsule;

const NAME: &std::ffi::CStr = c"arrow_array_stream";

/// Record batches of one schema, read once through `__arrow_c_stream__` (`pl.DataFrame(stream)`).
#[pyclass(module = "flatread._native")]
pub struct Stream(Option<(Vec<RecordBatch>, SchemaRef)>);

impl Stream {
    pub fn new(batches: Vec<RecordBatch>, schema: SchemaRef) -> Self {
        Self(Some((batches, schema)))
    }
}

#[pymethods]
impl Stream {
    /// Export the batches as an `ArrowArrayStream` capsule, once.
    #[pyo3(signature = (requested_schema = None))]
    fn __arrow_c_stream__<'py>(
        &mut self,
        py: Python<'py>,
        requested_schema: Option<Bound<'py, PyAny>>,
    ) -> PyResult<Bound<'py, PyCapsule>> {
        drop(requested_schema); // the batches' own schema is the only one they have
        let (batches, schema) = self.0.take().ok_or_else(|| PyValueError::new_err("the stream has been read"))?;
        let reader = RecordBatchIterator::new(batches.into_iter().map(Ok), schema);
        PyCapsule::new_with_value(py, FFI_ArrowArrayStream::new(Box::new(reader)), NAME)
    }
}

/// The record batches of *frame*, a polars `DataFrame`, and their schema: a batch a chunk, where its columns are
/// chunked alike, as a frame read from a stream of batches is (a CSV split in pieces), and one batch of each column
/// rechunked otherwise. A frame's own `__arrow_c_stream__` would copy each column into one chunk first; a column's
/// exports its chunks as they lie.
pub fn import(frame: &Bound<'_, PyAny>) -> PyResult<(Vec<RecordBatch>, SchemaRef)> {
    let failed = |e: arrow_schema::ArrowError| PyValueError::new_err(format!("the frame's Arrow stream: {e}"));
    let (mut fields, mut columns) = (Vec::new(), Vec::new());
    for column in frame.call_method0("get_columns")?.try_iter()? {
        let capsule = column?.call_method0("__arrow_c_stream__")?.cast_into::<PyCapsule>()?;
        let pointer = capsule.pointer_checked(Some(NAME))?;
        // SAFETY: the capsule is an `arrow_array_stream`, its pointer (checked non-null) the `ArrowArrayStream` its
        // exporter made, as the PyCapsule interface specifies; `from_raw` moves the stream out, leaving the released,
        // empty one the capsule's destructor then skips.
        #[allow(unsafe_code)]
        let reader = unsafe { ArrayStreamReader::from_raw(pointer.as_ptr().cast()) }.map_err(failed)?;
        fields.push(Arc::clone(arrow_array::ArrayReader::field(&reader)));
        columns.push(reader.collect::<Result<Vec<ArrayRef>, _>>().map_err(failed)?);
    }
    let lengths: Vec<usize> = columns.first().map(|chunks| chunks.iter().map(Array::len).collect()).unwrap_or_default();
    if columns.iter().any(|chunks| !chunks.iter().map(Array::len).eq(lengths.iter().copied())) {
        return import(&frame.call_method0("rechunk")?);
    }
    let schema = Arc::new(Schema::new(fields));
    let batches = lengths
        .iter()
        .enumerate()
        .map(|(at, &rows)| {
            let options = RecordBatchOptions::new().with_row_count(Some(rows));
            let chunks = columns.iter().map(|chunks| Arc::clone(&chunks[at])).collect();
            RecordBatch::try_new_with_options(Arc::clone(&schema), chunks, &options).map_err(failed)
        })
        .collect::<PyResult<Vec<_>>>()?;
    Ok((batches, schema))
}
