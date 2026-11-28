//! Record batches across the Arrow `PyCapsule` interface, with no copy and no polars crate: [`Stream`] hands batches
//! to polars (`pl.DataFrame(stream)`), [`import`] takes a frame's batches from it.

use arrow_array::ffi_stream::{FFI_ArrowArrayStream, RecordBatchStreamReader};
use arrow_array::{RecordBatch, RecordBatchIterator, RecordBatchReader};
use arrow_schema::SchemaRef;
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

/// The record batches of *frame*, any object exporting `__arrow_c_stream__` (a polars `DataFrame`), and their schema.
pub fn import(frame: &Bound<'_, PyAny>) -> PyResult<(Vec<RecordBatch>, SchemaRef)> {
    let capsule = frame.call_method0("__arrow_c_stream__")?.cast_into::<PyCapsule>()?;
    let pointer = capsule.pointer_checked(Some(NAME))?;
    // SAFETY: the capsule is an `arrow_array_stream`, its pointer (checked non-null) the `ArrowArrayStream` its
    // exporter made, as the PyCapsule interface specifies; `from_raw` moves the stream out, leaving the released,
    // empty one the capsule's destructor then skips.
    #[allow(unsafe_code)]
    let reader = unsafe { RecordBatchStreamReader::from_raw(pointer.as_ptr().cast()) }
        .map_err(|e| PyValueError::new_err(format!("the frame's Arrow stream: {e}")))?;
    let schema = reader.schema();
    let batches = reader
        .collect::<Result<Vec<_>, _>>()
        .map_err(|e| PyValueError::new_err(format!("the frame's Arrow stream: {e}")))?;
    Ok((batches, schema))
}
