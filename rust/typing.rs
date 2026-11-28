//! A text column typed as a plain field (text, a whole number, a number, a boolean), cell for cell as the engine's
//! polars expressions typed it: `flatread.next._engine.Engine._fused` before the native core.
//!
//! A cell is first *blanked*: null where it is empty, one of the file's words for no value, or (outside an exact
//! format's text) whitespace alone; a field kept as written keeps every cell. A whole number is then `i64`'s text
//! (an optional sign and ASCII digits, as polars' cast reads it, and Rust's `i64::from_str`), a number `f64`'s (Rust's
//! `f64::from_str`, the syntax and rounding polars' cast reads: `inf` and `nan` in any case, `1.` and `.5`), and a
//! boolean `true` or `false`. A number is read from the cell trimmed of whitespace (`str::trim`, polars'
//! `strip_chars()`), except in an exact format. A float cell whose digits before any exponent are not all zero but
//! which reads as 0.0 (`1e-400`) underflows. A column holding a cell none of this reads is *refused*: the engine reads
//! it again in polars, to name the cell. `tests/test_native.py` holds every rule to polars.

use std::sync::Arc;

use arrow_array::builder::{BooleanBuilder, Float64Builder, Int64Builder, StringViewBuilder};
use arrow_array::cast::AsArray;
use arrow_array::iterator::ArrayIter;
use arrow_array::{Array, ArrayAccessor, ArrayRef, StringViewArray};
use arrow_buffer::{Buffer, NullBuffer};
use arrow_schema::DataType;

/// The field a column is typed as.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Scalar {
    Text,
    Whole,
    Number,
    Boolean,
}

/// How a column's cells are read.
pub struct Rules<'a> {
    pub scalar: Scalar,
    /// The file's words for no value.
    pub nulls: &'a [String],
    /// The format writes each cell exactly (a CSV's): a number is not trimmed, a text cell of spaces is text.
    pub exact: bool,
    /// The field keeps each cell exactly as written: none is blanked.
    pub as_written: bool,
}

impl Rules<'_> {
    /// The cell's text where it holds a value, `None` where it holds none.
    fn blanked<'t>(&self, cell: Option<&'t str>) -> Option<&'t str> {
        let cell = cell?;
        if self.as_written {
            return Some(cell);
        }
        let blank = cell.is_empty()
            || (!(self.exact && self.scalar == Scalar::Text) && cell.trim().is_empty())
            || self.nulls.iter().any(|word| word == cell);
        (!blank).then_some(cell)
    }

    /// The text a number is read from.
    fn number<'t>(&self, cell: &'t str) -> &'t str {
        if self.exact { cell } else { cell.trim() }
    }
}

/// Whether *cell*, read as 0.0, writes digits that are not all zero before any exponent: it underflowed.
fn underflows(cell: &str) -> bool {
    cell.split(['e', 'E']).next().is_some_and(|digits| digits.bytes().any(|b| (b'1'..=b'9').contains(&b)))
}

/// Type *cells*, a text column of any Arrow string type, by *rules*; `None` where a cell is refused.
pub fn type_column(cells: &dyn Array, rules: &Rules<'_>) -> Option<ArrayRef> {
    match cells.data_type() {
        DataType::Utf8View if rules.scalar == Scalar::Text => Some(Arc::new(text_view(cells.as_string_view(), rules))),
        DataType::Utf8View => typed(cells.as_string_view(), rules),
        DataType::Utf8 => typed(cells.as_string::<i32>(), rules),
        DataType::LargeUtf8 => typed(cells.as_string::<i64>(), rules),
        DataType::Null => typed(&StringViewArray::new_null(cells.len()), rules),
        _ => None,
    }
}

/// A view column's text, blanked: its views as they are, under new nulls, its text copied out of buffers it holds
/// less than half of (a CSV's body, which every column's views share), so a frame does not keep the whole body alive.
fn text_view(cells: &StringViewArray, rules: &Rules<'_>) -> StringViewArray {
    let nulls = NullBuffer::from_iter(ArrayIter::new(cells).map(|cell| rules.blanked(cell).is_some()));
    // SAFETY: the views and buffers are a valid array's, unchanged; only which cells are null changes, and a null's
    // view need be no particular one. So `try_new` would not error, as `new_unchecked` requires.
    #[allow(unsafe_code)]
    let text =
        unsafe { StringViewArray::new_unchecked(cells.views().clone(), Arc::clone(cells.data_buffers()), Some(nulls)) };
    let buffers: usize = text.data_buffers().iter().map(Buffer::len).sum();
    let held: usize = text.iter().flatten().map(str::len).filter(|&len| len > 12).sum();
    if held * 2 < buffers { text.gc() } else { text }
}

fn typed<'a, A: ArrayAccessor<Item = &'a str> + Copy>(cells: A, rules: &Rules<'_>) -> Option<ArrayRef> {
    let len = cells.len();
    let texts = ArrayIter::new(cells).map(|cell| rules.blanked(cell));
    Some(match rules.scalar {
        Scalar::Text => {
            let mut values = StringViewBuilder::with_capacity(len);
            texts.for_each(|cell| values.append_option(cell));
            Arc::new(values.finish())
        }
        Scalar::Whole => {
            let mut values = Int64Builder::with_capacity(len);
            for cell in texts {
                values.append_option(cell.map(|c| rules.number(c).parse::<i64>()).transpose().ok()?);
            }
            Arc::new(values.finish())
        }
        Scalar::Number => {
            let mut values = Float64Builder::with_capacity(len);
            for cell in texts {
                let value = cell.map(|c| rules.number(c).parse::<f64>()).transpose().ok()?;
                if value == Some(0.0) && cell.is_some_and(underflows) {
                    return None;
                }
                values.append_option(value);
            }
            Arc::new(values.finish())
        }
        Scalar::Boolean => {
            let mut values = BooleanBuilder::with_capacity(len);
            for cell in texts {
                values.append_option(match cell {
                    None => None,
                    Some("true") => Some(true),
                    Some("false") => Some(false),
                    Some(_) => return None,
                });
            }
            Arc::new(values.finish())
        }
    })
}
