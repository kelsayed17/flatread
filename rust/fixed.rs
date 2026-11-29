//! A fixed-width table's lines cut at their spans, as `flatread.next.Fixed`'s grid cut them in polars before the
//! native core: a line is *laid out* where it is as many characters long as the last span's end and holds only spaces
//! between its spans, and each of its cells is then its span's characters stripped of spaces (U+0020 alone, as
//! polars' `strip_chars(" ")`); any other line, a null one too, holds no cell. A span counts characters, as polars'
//! `str.slice` does. `tests/test_native.py` holds every line to those expressions.

use std::sync::Arc;

use arrow_array::builder::{Int64Builder, StringViewBuilder};
use arrow_array::cast::AsArray;
use arrow_array::iterator::ArrayIter;
use arrow_array::{Array, ArrayAccessor, ArrayRef, StringViewArray};
use arrow_schema::DataType;

/// The cell columns of *lines*, a column of any Arrow string type, cut at *spans* (each a `(start, end)` of
/// characters, in order and apart), then their width column; `None` for a column of another type.
pub fn cut(lines: &dyn Array, spans: &[(usize, usize)]) -> Option<Vec<ArrayRef>> {
    match lines.data_type() {
        DataType::Utf8View => Some(cut_lines(lines.as_string_view(), spans)),
        DataType::Utf8 => Some(cut_lines(lines.as_string::<i32>(), spans)),
        DataType::LargeUtf8 => Some(cut_lines(lines.as_string::<i64>(), spans)),
        DataType::Null => Some(cut_lines(&StringViewArray::new_null(lines.len()), spans)),
        _ => None,
    }
}

fn cut_lines<'a, A: ArrayAccessor<Item = &'a str> + Copy>(lines: A, spans: &[(usize, usize)]) -> Vec<ArrayRef> {
    let mut cells: Vec<_> = spans.iter().map(|_| StringViewBuilder::with_capacity(lines.len())).collect();
    let mut widths = Int64Builder::with_capacity(lines.len());
    let width = spans.last().map_or(0, |&(_, end)| end);
    let mut places = Vec::new(); // a line's characters' byte offsets, then its length: for a line not ASCII
    for line in ArrayIter::new(lines) {
        let line = line.unwrap_or_default();
        let ascii = line.is_ascii();
        if !ascii {
            places.clear();
            places.extend(line.char_indices().map(|(at, _)| at));
            places.push(line.len());
        }
        let chars = if ascii { line.len() } else { places.len() - 1 };
        let byte = |at: usize| if ascii { at } else { places[at] };
        // Each span within the line, which is as long as the last span's end, and a space a character before it.
        let mut laid = chars == width;
        let mut last = 0;
        for &(start, end) in spans {
            if !laid {
                break;
            }
            laid = line[byte(last)..byte(start)].bytes().all(|b| b == b' ');
            last = end;
        }
        if laid {
            for (&(start, end), cells) in spans.iter().zip(&mut cells) {
                cells.append_value(line[byte(start)..byte(end)].trim_matches(' '));
            }
        } else {
            cells.iter_mut().for_each(StringViewBuilder::append_null);
        }
        widths.append_value(if laid { spans.len() as i64 } else { 0 });
    }
    cells
        .into_iter()
        .map(|mut cells| Arc::new(cells.finish()) as ArrayRef)
        .chain(std::iter::once(Arc::new(widths.finish()) as ArrayRef))
        .collect()
}
