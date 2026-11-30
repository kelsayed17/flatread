//! An Excel 97 or 95 workbook (an `.xls`, BIFF5 or BIFF8) bounded before calamine opens it: calamine's `Xls::new`
//! builds every sheet's dense range as it opens the workbook (`parse_workbook`, `Range::from_sparse`, with no limit),
//! having reserved room for the cells each sheet's DIMENSIONS record declares, so the bound reads what calamine reads.
//! The workbook stream is read from its compound document as calamine's `cfb` module reads it ([`Compound`]), and its
//! BIFF records as `parse_workbook` reads them: the globals to their EOF, then each sheet from the place its BOUNDSHEET
//! record gives to its own EOF.
//!
//! This is the Python reading it replaced, word for word, which a hypothesis test holds it to
//! (`tests/support/xls_bound.py`): each refusal is its message, the same.

use std::collections::HashSet;

use crate::sheet::Bounds;

/// A compound document's header, its first 512 bytes; the sector ids that end a chain, mark a DIFAT sector, and begin
/// those no chain passes through; a mini sector's size, and the size of a stream under which it is in the mini stream.
const HEADER: usize = 512;
const END_OF_CHAIN: u32 = 0xFFFF_FFFE;
const DIFAT_SECTOR: u32 = 0xFFFF_FFFC;
const RESERVED: u32 = 0xFFFF_FFFA;
const MINI_SECTOR: u64 = 64;
const MINI_CUTOFF: u64 = 4096;
/// The streams calamine reads a workbook from, the first of them the document holds, in turn, in any case: an Excel
/// 97's, a 95's.
const WORKBOOK_STREAMS: [&str; 2] = ["Workbook", "Book"];

/// The BIFF records calamine reads as it opens a workbook: the globals' BOUNDSHEETs, each placing a sheet in the
/// stream, to their EOF; each sheet's DIMENSIONS, by which calamine reserves room for its cells, and its cells (a BLANK
/// or MULBLANK it does not read), each record opening with its row and column, a MULRK a run of them; a STRING, a
/// formula's text, is a cell at the place of the FORMULA before it, A1 before any. A sheet's BOF past its first opens
/// a substream nested in it (an embedded chart's), whose records, to its own EOF, are none of the sheet's.
const BOF: u16 = 0x0809;
const BOUNDSHEET: u16 = 0x0085;
const EOF: u16 = 0x000A;
const DIMENSIONS: u16 = 0x0200;
const FORMULA: u16 = 0x0006;
const MULRK: u16 = 0x00BD;
const STRING: u16 = 0x0207;
/// Whether a record of *kind* is a cell's: a FORMULA, a MULRK, an RSTRING, a LABELSST, a NUMBER, a LABEL, a BOOLERR or
/// an RK.
fn is_cell(kind: u16) -> bool {
    matches!(kind, FORMULA | MULRK | 0x00D6 | 0x00FD | 0x0203 | 0x0204 | 0x0205 | 0x027E)
}
/// The last first column of a DIMENSIONS record calamine keeps (MS-XLS's ColU): one past it is read as column 0.
const COLUMN_U: u32 = 0xFF;

/// Refuse the `.xls` *body* whose sheets calamine would build, or reserve room for, past *bounds*: a span or a declared
/// one past `bounds.cells` cells or `bounds.columns` columns, or sheets spanning past `bounds.cells` cells in all; and
/// one whose records overlap each other's or the globals', which calamine would read twice, or whose compound document
/// calamine cannot read, panics on, or loops in. `Ok` for a document holding no workbook stream, calamine's to refuse.
pub fn check(body: &[u8], bounds: Bounds) -> Result<(), String> {
    let Some(stream) = Compound::new(body)?.workbook()? else {
        return Ok(());
    };
    let end = stream.len();
    let (mut at, mut places) = (0, Vec::new());
    while at + 4 <= end {
        let (kind, size) = (word(&stream, at), usize::from(word(&stream, at + 2)));
        if at + 4 + size > end {
            break;
        }
        at += 4 + size;
        if kind == BOUNDSHEET && size >= 4 {
            places.push(u64::from(word(&stream, at - size)) | u64::from(word(&stream, at - size + 2)) << 16);
        } else if kind == EOF {
            break;
        }
    }
    places.sort_unstable();
    let mut total: u128 = 0;
    for (index, &place) in places.iter().enumerate() {
        let stop = places.get(index + 1).copied().unwrap_or(end as u64);
        if place < at as u64 {
            return Err(overlap());
        }
        let (rows, columns) = span(&stream, place, stop, bounds)?;
        refuse_span(rows, columns, "spans", bounds)?;
        total += u128::try_from(rows.max(0) * columns.max(0)).unwrap_or(0);
    }
    if total > bounds.cells as u128 {
        let cells = bounds.cells;
        return Err(format!(
            "the workbook's sheets span {total} cells in all, past the {cells} cells its sheets are read to"
        ));
    }
    Ok(())
}

fn overlap() -> String {
    "the workbook's sheets overlap each other or its globals: calamine would read their records twice".to_owned()
}

/// Refuse a sheet of *rows* by *columns* past *bounds*, as it *spans* them (its cells, or its DIMENSIONS).
fn refuse_span(rows: i64, columns: i64, spans: &str, bounds: Bounds) -> Result<(), String> {
    let (cells, most) = (bounds.cells, bounds.columns);
    let over = |value: i64, bound: usize| i128::from(value) > bound as i128;
    if rows > 0 && (over(columns, most) || i128::from(rows) * i128::from(columns) > cells as i128) {
        return Err(format!(
            "a sheet of the workbook {spans} {rows} rows by {columns} columns, past the {cells} cells and {most} columns \
             a sheet is read to"
        ));
    }
    Ok(())
}

/// The rows and columns of the grid calamine builds of the sheet at *place* of *stream*; a DIMENSIONS record declaring
/// past *bounds*, or a record reaching *stop*, where the next part of the stream begins, refused. A cell record too
/// short for its row and column, which calamine refuses with its workbook, places none.
fn span(stream: &[u8], place: u64, stop: u64, bounds: Bounds) -> Result<(i64, i64), String> {
    let end = stream.len() as u64;
    let (mut at, mut formula) = (place, (0_i64, 0_i64));
    let (mut low_row, mut low_column, mut high_row, mut high_column) = (1_i64 << 32, 1_i64 << 32, -1_i64, -1_i64);
    let (mut opened, mut nested) = (false, 0_usize); // the sheet's own BOF read, and the substreams it is inside
    while at + 4 <= end {
        if at >= stop {
            return Err(overlap());
        }
        let here = at as usize;
        let (kind, size) = (word(stream, here), usize::from(word(stream, here + 2)));
        if at + 4 + size as u64 > end {
            break;
        }
        let data = here + 4;
        at += 4 + size as u64;
        if nested > 0 {
            nested = match kind {
                BOF => nested + 1,
                EOF => nested - 1,
                _ => nested,
            };
            continue;
        }
        let (row, first, last);
        if kind == BOF {
            nested += usize::from(opened);
            opened = true;
            continue;
        } else if is_cell(kind) && size >= 4 {
            (row, first) = (i64::from(word(stream, data)), i64::from(word(stream, data + 2)));
            last = if kind == MULRK { first + run(stream, data, size) - 1 } else { first };
            if kind == FORMULA {
                formula = (row, first);
            }
        } else if kind == STRING {
            (row, first) = formula;
            last = first;
        } else if kind == DIMENSIONS {
            if let Some((rows, columns)) = declared(&stream[data..data + size]) {
                refuse_span(rows, columns, "declares, in its DIMENSIONS record,", bounds)?;
            }
            continue;
        } else if kind == EOF {
            break;
        } else {
            continue;
        }
        (low_row, high_row) = (low_row.min(row), high_row.max(row));
        (low_column, high_column) = (low_column.min(first), high_column.max(last));
    }
    Ok((high_row - low_row + 1, high_column - low_column + 1))
}

/// How many cells calamine reads of the MULRK record of *size* bytes at *at*: none of one it refuses. Its cells are the
/// 6-byte runs between its first column and its last, which calamine checks against the record's size in 16-bit
/// arithmetic, so a last column before the first wraps.
fn run(stream: &[u8], at: usize, size: usize) -> i64 {
    if size < 6 {
        return 0;
    }
    let (first, stated) = (word(stream, at + 2), word(stream, at + size - 2));
    let cells = usize::from(stated.wrapping_sub(first).wrapping_add(1));
    if size == 6 + 6 * cells { i64::try_from((size - 6) / 6).unwrap_or(0) } else { 0 }
}

/// The rows and columns a DIMENSIONS record's *data* has calamine reserve room for, as it reads them. A BIFF8 record's
/// rows are 32 bits, a BIFF5 one's 16 (one of 16 bytes is a BIFF8 one, its last two ignored); its last row and column
/// are one past the sheet's, and a first column past [`COLUMN_U`], or past the last, is read as 0. A last row before
/// the first wraps the rows at 2^32, as calamine's subtraction does. `None` for a record of another size, which
/// calamine refuses with its workbook.
fn declared(data: &[u8]) -> Option<(i64, i64)> {
    let (first, last, mut low, high) = match data.len() {
        10 => (word(data, 0).into(), word(data, 2).into(), word(data, 4).into(), u32::from(word(data, 6))),
        14 | 16 => (double(data, 0), double(data, 4), word(data, 8).into(), u32::from(word(data, 10))),
        _ => return None,
    };
    if low > COLUMN_U || high < low {
        low = 0;
    }
    if last == 0 || high == 0 {
        return Some((1, 1)); // no span declared: calamine reserves one cell
    }
    Some((i64::from(last.wrapping_sub(first)), i64::from(high - low)))
}

/// The little-endian 16-bit word at *at* of *data*, 0 past its end.
fn word(data: &[u8], at: usize) -> u16 {
    data.get(at..at + 2).map_or(0, |bytes| u16::from_le_bytes([bytes[0], bytes[1]]))
}

/// The little-endian 32-bit word at *at* of *data*, 0 past its end.
fn double(data: &[u8], at: usize) -> u32 {
    data.get(at..at + 4).map_or(0, |bytes| u32::from_le_bytes([bytes[0], bytes[1], bytes[2], bytes[3]]))
}

/// The little-endian 64-bit word at *at* of *data*.
fn quad(data: &[u8], at: usize) -> u64 {
    data.get(at..at + 8).map_or(0, |bytes| u64::from_le_bytes(bytes.try_into().unwrap_or([0; 8])))
}

/// *chunk*'s whole little-endian 32-bit words, as calamine reads a sector's ids.
fn words(chunk: &[u8]) -> impl Iterator<Item = u32> + '_ {
    chunk.as_chunks::<4>().0.iter().map(|&bytes| u32::from_le_bytes(bytes))
}

fn not_compound(why: &str) -> String {
    format!("the body is not a readable Excel workbook: {why}")
}

/// Where a chain's sectors are read from: the document's own sectors, or its mini stream's.
#[derive(Clone, Copy)]
enum Sectors {
    Own,
    Mini,
}

/// A compound document's sectors and directory, read as calamine reads them (its `cfb` module). Its sectors are of
/// 512 or 4,096 bytes after the header, which fills the first; its FAT is the sectors its DIFAT lists, the header's
/// 109 ids and its chain of DIFAT sectors; its directory is a chain, of 128-byte entries, the first the root, whose
/// stream is the mini stream. A document calamine cannot read is refused, as is a chain that loops, which calamine
/// follows without end, and a DIFAT listing a FAT sector twice, which calamine reads twice.
struct Compound<'a> {
    data: &'a [u8],
    size: u64,
    last: u64,
    fat: Vec<u32>,
    names: Vec<String>,
    starts: Vec<u32>,
    lengths: Vec<u64>,
    mini: Vec<u8>,
    mini_fat: Option<Vec<u32>>,
}

impl<'a> Compound<'a> {
    fn new(body: &'a [u8]) -> Result<Self, String> {
        let (shift, mini_shift) = if body.len() >= HEADER { (word(body, 30), word(body, 32)) } else { (0, 0) };
        if !matches!(shift, 9 | 12) || mini_shift != 6 {
            let length = body.len();
            return Err(not_compound(&format!(
                "its {length} bytes are no compound document of sectors of 512 or 4,096 bytes"
            )));
        }
        let size = 1_u64 << shift;
        if (body.len() as u64) < size {
            return Err(not_compound("its header is cut"));
        }
        let data = &body[size as usize..];
        let last = body.len() as u64 / size;
        let mut compound = Compound {
            data,
            size,
            last,
            fat: Vec::new(),
            names: Vec::new(),
            starts: Vec::new(),
            lengths: Vec::new(),
            mini: Vec::new(),
            mini_fat: None,
        };
        let (mut difat, mut sid, mut seen) =
            (words(&body[76..HEADER]).collect::<Vec<_>>(), double(body, 68), HashSet::new());
        while sid < RESERVED {
            // each DIFAT sector's last word is the next one's
            if !seen.insert(sid) {
                return Err(not_compound(&format!("its DIFAT loops at sector {sid}")));
            }
            difat.extend(words(compound.sector(sid, Sectors::Own)?));
            sid = difat.pop().unwrap_or(END_OF_CHAIN);
        }
        let (mut fat, mut listed) = (Vec::new(), HashSet::new());
        for &id in difat.iter().filter(|&&id| id < DIFAT_SECTOR) {
            // calamine reads a FAT sector each time the DIFAT lists it: one listed over and over is a FAT of many bodies
            if !listed.insert(id) {
                return Err(not_compound(&format!("its DIFAT lists the FAT's sector {id} twice")));
            }
            fat.extend(words(compound.sector(id, Sectors::Own)?));
        }
        compound.fat = fat;
        // A last entry cut short calamine drops: the directory is its whole entries.
        let directory = compound.chain(double(body, 48), Table::Fat, None, Sectors::Own)?;
        for entry in directory.as_chunks::<128>().0 {
            let units = entry[..64].as_chunks::<2>().0.iter().map(|&unit| u16::from_le_bytes(unit));
            let name: String = char::decode_utf16(units).map(|unit| unit.unwrap_or('\u{FFFD}')).collect();
            compound.names.push(name.split('\0').next().unwrap_or_default().to_owned());
            compound.starts.push(double(entry, 116));
            // A stream's length: 32 bits beside sectors of 512 bytes, 64 beside sectors of 4,096.
            compound.lengths.push(if size == HEADER as u64 { u64::from(double(entry, 120)) } else { quad(entry, 120) });
        }
        if compound.starts.is_empty() || (word(body, 26) != 3 && compound.starts[0] == END_OF_CHAIN) {
            return Err(not_compound("its root directory is empty"));
        }
        // The mini stream, the root's, and the mini FAT, which calamine reads as it opens a document listing a mini FAT.
        let (first, count) = (double(body, 60), double(body, 64));
        if count != 0 {
            compound.mini = compound.chain(compound.starts[0], Table::Fat, Some(compound.lengths[0]), Sectors::Own)?;
            let mini_fat = compound.chain(first, Table::Fat, Some(u64::from(count) * size), Sectors::Own)?;
            compound.mini_fat = Some(words(&mini_fat).collect());
        }
        Ok(compound)
    }

    /// The sector *sid* of the document's own sectors, or of its mini stream's (eight a sector, as a 512-byte sector
    /// holds, the last calamine bounds a mini sector by).
    fn sector(&self, sid: u32, sectors: Sectors) -> Result<&[u8], String> {
        let (data, bound, width) = match sectors {
            Sectors::Own => (self.data, self.last, self.size),
            Sectors::Mini => (self.mini.as_slice(), self.last * 8, MINI_SECTOR),
        };
        let start = u64::from(sid) * width;
        if u64::from(sid) > bound || start > data.len() as u64 {
            return Err(not_compound(&format!("its sector {sid} is past its end")));
        }
        let (start, end) = (start as usize, (start + width).min(data.len() as u64) as usize);
        Ok(&data[start..end])
    }

    /// The chain of sectors from *start* through *table*, cut at *length*.
    fn chain(&self, start: u32, table: Table, length: Option<u64>, sectors: Sectors) -> Result<Vec<u8>, String> {
        let (mut out, mut seen, mut sid) = (Vec::new(), HashSet::new(), start);
        let ids: &[u32] = match table {
            Table::Fat => &self.fat,
            Table::Mini => self.mini_fat.as_deref().unwrap_or_default(),
        };
        while sid != END_OF_CHAIN {
            if !seen.insert(sid) {
                return Err(not_compound(&format!("its chain of sectors loops at sector {sid}")));
            }
            out.extend_from_slice(self.sector(sid, sectors)?);
            if length.is_some_and(|length| out.len() as u64 >= length) {
                break;
            }
            let Some(&next) = ids.get(sid as usize) else {
                return Err(not_compound(&format!("its sector {sid} is past its allocation table")));
            };
            sid = next;
        }
        if let Some(length) = length {
            out.truncate(usize::try_from(length).unwrap_or(usize::MAX));
        }
        Ok(out)
    }

    /// The workbook stream calamine reads, the first of [`WORKBOOK_STREAMS`] held, in any case, or `None`.
    fn workbook(&self) -> Result<Option<Vec<u8>>, String> {
        let named = |name: &String, stream: &str| name.as_bytes().eq_ignore_ascii_case(stream.as_bytes());
        let Some(found) =
            WORKBOOK_STREAMS.iter().find_map(|stream| self.names.iter().position(|name| named(name, stream)))
        else {
            return Ok(None);
        };
        let (start, length) = (self.starts[found], self.lengths[found]);
        if length >= MINI_CUTOFF {
            return self.chain(start, Table::Fat, Some(length), Sectors::Own).map(Some);
        }
        if self.mini_fat.is_none() {
            return Err(not_compound("its workbook stream lies in a mini stream it holds none of"));
        }
        self.chain(start, Table::Mini, Some(length), Sectors::Mini).map(Some)
    }
}

/// The allocation table a chain follows: the FAT, or the mini FAT.
#[derive(Clone, Copy)]
enum Table {
    Fat,
    Mini,
}
