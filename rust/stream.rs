//! A record batch handed to polars through the Arrow `PyCapsule` interface, with no copy and no polars crate.

use arrow_array::ffi_stream::FFI_ArrowArrayStream;
use arrow_array::{RecordBatch, RecordBatchIterator};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyCapsule;

/// One record batch, read once through `__arrow_c_stream__` (``pl.DataFrame(stream)``).
#[pyclass(module = "flatread._native")]
pub struct Stream(Option<RecordBatch>);

impl Stream {
    pub fn new(batch: RecordBatch) -> Self {
        Self(Some(batch))
    }
}

#[pymethods]
impl Stream {
    /// Export the batch as an `ArrowArrayStream` capsule; it holds one batch, so it is read once.
    #[pyo3(signature = (requested_schema = None))]
    fn __arrow_c_stream__<'py>(
        &mut self,
        py: Python<'py>,
        requested_schema: Option<Bound<'py, PyAny>>,
    ) -> PyResult<Bound<'py, PyCapsule>> {
        drop(requested_schema); // the batch's own schema is the only one it has
        let batch = self.0.take().ok_or_else(|| PyValueError::new_err("the stream has been read"))?;
        let schema = batch.schema();
        let reader = RecordBatchIterator::new([Ok(batch)], schema);
        PyCapsule::new_with_value(py, FFI_ArrowArrayStream::new(Box::new(reader)), c"arrow_array_stream")
    }
}
