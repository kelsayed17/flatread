//! An Excel 97 or 95 workbook (an `.xls`, BIFF5 or BIFF8) bounded before calamine opens it: calamine's `Xls::new`
//! builds every sheet's dense range as it opens the workbook (`parse_workbook`, `Range::from_sparse`, held only to 100
//! million cells), copies a shared string into each cell naming it, and decodes a shared formula for each cell it
//! covers, so the bound reads what calamine reads. The workbook stream is read from its compound document by the very
//! `cfb` crate calamine 0.39 reads it with, as calamine reads it ([`workbook`]): the stream walked is the one calamine
//! parses. Its BIFF records are walked as `parse_workbook` reads them: the globals to their EOF, their code page and
//! shared strings among them, then each sheet from the place its BOUNDSHEET record gives to its own EOF.
//!
//! The walk is the Python reading it replaced, word for word, which a hypothesis test holds it to
//! (`tests/support/xls_bound.py`): each refusal is its message, the same.

use std::collections::HashSet;
use std::io::{Cursor, Read};

use encoding_rs::{Encoding, UTF_16LE};

use crate::sheet::Bounds;

/// The BIFF records calamine reads as it opens a workbook: the globals' BOUNDSHEETs, each placing a sheet in the
/// stream, their CODEPAGE, by which it decodes their text, and their SST, the shared strings, read on into the CONTINUE
/// records after it, to their EOF; each sheet's cells (a BLANK or MULBLANK it does not read), each record opening with
/// its row and column, a MULRK a run of them, a LABELSST naming a shared string; a STRING, a formula's text, is a cell
/// at the place of the FORMULA before it, A1 before any; a `ShrFmla` or an Array, a formula shared by the cells of a
/// range. A sheet's BOF past its first opens a substream nested in it (an embedded chart's), whose records, to its own
/// EOF, are none of the sheet's.
const BOF: u16 = 0x0809;
const BOUNDSHEET: u16 = 0x0085;
const CODEPAGE: u16 = 0x0042;
const CONTINUE: u16 = 0x003C;
const EOF: u16 = 0x000A;
const FORMULA: u16 = 0x0006;
const LABELSST: u16 = 0x00FD;
const MULRK: u16 = 0x00BD;
const SST: u16 = 0x00FC;
const STRING: u16 = 0x0207;
const SHARED: u16 = 0x04BC;
const ARRAY: u16 = 0x0221;
/// Whether a record of *kind* is a cell's: a FORMULA, a MULRK, an RSTRING, a NUMBER, a LABEL, a BOOLERR or an RK (a
/// LABELSST is one where it names a shared string).
fn is_cell(kind: u16) -> bool {
    matches!(kind, FORMULA | MULRK | 0x00D6 | 0x0203 | 0x0204 | 0x0205 | 0x027E)
}
/// The columns past which calamine looks a shared formula's range up for each cell it covers by a scan of them all.
const WIDE: u32 = 64;

/// The bytes of text a workbook's sheets hold at most for each of its bytes, and however few its bytes, 16 MiB:
/// flatread's `TEXT_A_BYTE` and `FEWEST_TEXT`, the bound a sheet's cells' text is read to.
const TEXT_A_BYTE: usize = 256;
const FEWEST_TEXT: usize = 1 << 24;

/// Refuse the `.xls` *body* whose sheets calamine would build past *bounds*: a span past `bounds.cells` cells or
/// `bounds.columns` columns, or sheets spanning past `bounds.cells` cells in all; text past `TEXT_A_BYTE` bytes a
/// byte of the body (`FEWEST_TEXT` for less), each cell naming a shared string its text twice and each cell of a shared
/// formula the formula's bytes and the wide ranges calamine scans for it; one whose records overlap each other's or the
/// globals', which calamine would read twice; and a compound document whose DIFAT lists a FAT sector twice, which cfb
/// reads each time. `Ok` for a body whose workbook stream calamine cannot read, calamine's to refuse.
pub fn check(body: &[u8], bounds: Bounds) -> Result<(), String> {
    listed_once(body)?;
    let Some(stream) = workbook(body) else {
        return Ok(());
    };
    let end = stream.len();
    let (mut at, mut places, mut strings, mut encoding) = (0, Vec::new(), Vec::new(), UTF_16LE);
    while let Some(record) = record(&stream, at) {
        at = record.next;
        match record.kind {
            BOUNDSHEET if record.data.len() >= 4 => places.push(u64::from(double(record.data, 0))),
            // calamine refuses a code page it lacks, or a record of no code page, before it builds a sheet
            CODEPAGE => match codepage::to_encoding(word(record.data, 0)).filter(|_| record.data.len() >= 2) {
                Some(named) => encoding = named,
                None => return Ok(()),
            },
            SST => match shared(&record, encoding) {
                Some(read) => strings = read,
                None => return Ok(()), // calamine fails on it, or panics, before it builds a sheet
            },
            EOF => break,
            _ => {}
        }
    }
    places.sort_unstable();
    let (mut total, mut text): (u128, u128) = (0, 0);
    let most = body.len().saturating_mul(TEXT_A_BYTE).max(FEWEST_TEXT);
    for (index, &place) in places.iter().enumerate() {
        let stop = places.get(index + 1).copied().unwrap_or(end as u64);
        if place < at as u64 {
            return Err(overlap());
        }
        let sheet = span(&stream, place, stop, &strings)?;
        refuse_span(sheet.rows, sheet.columns, bounds)?;
        total += u128::try_from(sheet.rows.max(0) * sheet.columns.max(0)).unwrap_or(0);
        text += sheet.text;
        if text > most as u128 {
            let bytes = body.len();
            return Err(format!(
                "the workbook's shared strings and shared formulas make past the {most} bytes of text a workbook of \
                 {bytes} bytes is read to, a shared string counted twice a cell naming it"
            ));
        }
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

/// Refuse a sheet of *rows* by *columns* past *bounds*.
fn refuse_span(rows: i64, columns: i64, bounds: Bounds) -> Result<(), String> {
    let (cells, most) = (bounds.cells, bounds.columns);
    let over = |value: i64, bound: usize| i128::from(value) > bound as i128;
    if rows > 0 && (over(columns, most) || i128::from(rows) * i128::from(columns) > cells as i128) {
        return Err(format!(
            "a sheet of the workbook spans {rows} rows by {columns} columns, past the {cells} cells and {most} columns \
             a sheet is read to"
        ));
    }
    Ok(())
}

/// A BIFF record as calamine's `RecordIter` reads it: its kind, its data, the CONTINUE records after it, and where the
/// next record begins.
struct Record<'a> {
    kind: u16,
    data: &'a [u8],
    continues: Vec<&'a [u8]>,
    next: usize,
}

/// The record at *at* of *stream*, or `None` at its end or where a record is cut short, which ends calamine's read.
fn record(stream: &[u8], at: usize) -> Option<Record<'_>> {
    let (kind, size) = (word(stream, at), usize::from(word(stream, at + 2)));
    if at + 4 + size > stream.len() {
        return None;
    }
    let (data, mut next, mut continues) = (&stream[at + 4..at + 4 + size], at + 4 + size, Vec::new());
    while stream.len() > next + 4 && word(stream, next) == CONTINUE {
        let size = usize::from(word(stream, next + 2));
        if next + 4 + size > stream.len() {
            return None;
        }
        continues.push(&stream[next + 4..next + 4 + size]);
        next += 4 + size;
    }
    Some(Record { kind, data, continues, next })
}

/// A sheet as calamine builds it: its rows and columns, and the text its cells' shared strings and shared formulas
/// make, each shared string counted twice (calamine's copy of it, then the grid's and its row's raw text).
struct Sheet {
    rows: i64,
    columns: i64,
    text: u128,
}

/// The sheet at *place* of *stream*, its shared strings' lengths *strings*; a record reaching *stop*, where the next
/// part of the stream begins, refused. A cell record too short for its row and column, which calamine refuses with its
/// workbook, places none, as does a LABELSST naming no string of the workbook's, which calamine skips.
fn span(stream: &[u8], place: u64, stop: u64, strings: &[usize]) -> Result<Sheet, String> {
    let (mut at, mut formula, mut text) = (usize::try_from(place).unwrap_or(usize::MAX), (0_i64, 0_i64), 0_u128);
    let (mut low_row, mut low_column, mut high_row, mut high_column) = (1_i64 << 32, 1_i64 << 32, -1_i64, -1_i64);
    let (mut opened, mut nested) = (false, 0_usize); // the sheet's own BOF read, and the substreams it is inside
    let (mut shared_cells, mut longest, mut wide) = (0_u128, 0_usize, 0_u128);
    while at.saturating_add(4) <= stream.len() {
        if at as u64 >= stop {
            return Err(overlap());
        }
        let Some(record) = record(stream, at) else {
            break;
        };
        let (kind, data) = (record.kind, record.data);
        at = record.next;
        if nested > 0 {
            nested = match kind {
                BOF => nested + 1,
                EOF => nested - 1,
                _ => nested,
            };
            continue;
        }
        let (row, first, last);
        let string = if kind == LABELSST { named(data, strings) } else { None };
        if kind == BOF {
            nested += usize::from(opened);
            opened = true;
            continue;
        } else if (is_cell(kind) && data.len() >= 4) || string.is_some() {
            (row, first) = (i64::from(word(data, 0)), i64::from(word(data, 2)));
            last = if kind == MULRK { first + run(data) - 1 } else { first };
            if kind == FORMULA {
                formula = (row, first);
                shared_cells += u128::from(is_shared(data));
            }
            text += 2 * string.unwrap_or(0) as u128;
        } else if kind == STRING {
            (row, first) = formula;
            last = first;
        } else if kind == SHARED || kind == ARRAY {
            // calamine keeps the range and the formula after it: its tokens from byte 8 of a `ShrFmla`, 12 of an Array.
            let tokens = data.len().saturating_sub(if kind == SHARED { 8 } else { 12 });
            if data.len() >= 6 && tokens > 0 {
                longest = longest.max(tokens);
                wide += u128::from(u32::from(data[5]).saturating_sub(u32::from(data[4])) >= WIDE);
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
    // Each cell of a shared formula is decoded from its formula's tokens, its range found among the wide ones by scan.
    text += shared_cells * (longest as u128 + wide);
    Ok(Sheet { rows: high_row - low_row + 1, columns: high_column - low_column + 1, text })
}

/// The length of the shared string a LABELSST's *data* names, of *strings*: `None` for one too short, which calamine
/// refuses with its workbook, or naming none, which it skips.
fn named(data: &[u8], strings: &[usize]) -> Option<usize> {
    if data.len() < 10 {
        return None;
    }
    strings.get(usize::try_from(double(data, 6)).ok()?).copied()
}

/// Whether a FORMULA's *data* is a cell of a shared or an array formula, as calamine tells one: its tokens' count past
/// 0, all of them in the record, the first a `PtgExp`.
fn is_shared(data: &[u8]) -> bool {
    let tokens = data.get(20..).unwrap_or_default();
    let count = usize::from(word(tokens, 0));
    tokens.len() >= 3 && count > 0 && tokens.len() >= 2 + count && tokens[2] == 0x01
}

/// How many cells calamine reads of the MULRK record *data*: none of one it refuses. Its cells are the 6-byte runs
/// between its first column and its last, which calamine checks against the record's size in 16-bit arithmetic, so a
/// last column before the first wraps.
fn run(data: &[u8]) -> i64 {
    let size = data.len();
    if size < 6 {
        return 0;
    }
    let (first, stated) = (word(data, 2), word(data, size - 2));
    let cells = usize::from(stated.wrapping_sub(first).wrapping_add(1));
    if size == 6 + 6 * cells { i64::try_from((size - 6) / 6).unwrap_or(0) } else { 0 }
}

/// The UTF-8 lengths of the shared strings of the SST *record*, decoded by *encoding* as calamine's `parse_sst` decodes
/// them, each `XLUnicodeRichExtendedString` read on into the CONTINUE records; `None` where calamine fails or panics.
fn shared(record: &Record<'_>, encoding: &'static Encoding) -> Option<Vec<usize>> {
    let mut reader = Reader { data: record.data.get(8..)?, continues: &record.continues };
    let (mut lengths, mut text) = (Vec::new(), String::new());
    while !reader.data.is_empty() || reader.next() {
        if reader.data.is_empty() {
            lengths.push(0); // calamine reads an empty CONTINUE record as an empty string
            continue;
        }
        if reader.data.len() < 3 {
            return None;
        }
        let (count, flags) = (usize::from(word(reader.data, 0)), reader.data[2]);
        reader.data = &reader.data[3..];
        let runs = if flags & 0x8 == 0 { 0 } else { reader.number(2)? as usize };
        let extra = if flags & 0x4 == 0 { 0 } else { reader.number(4)? as usize };
        text.clear();
        reader.characters(encoding, count, flags & 0x1 != 0, &mut text)?;
        lengths.push(text.len());
        reader.skip(runs * 4)?;
        reader.skip(extra)?;
    }
    Some(lengths)
}

/// A record's data read on into its CONTINUE records, as calamine's `Record` reads it.
struct Reader<'a, 'r> {
    data: &'a [u8],
    continues: &'r [&'a [u8]],
}

impl Reader<'_, '_> {
    /// Move to the next CONTINUE record, if any.
    fn next(&mut self) -> bool {
        let Some((&first, rest)) = self.continues.split_first() else {
            return false;
        };
        (self.data, self.continues) = (first, rest);
        true
    }

    /// The next *width* bytes, a little-endian number, as calamine's `read_u16` and `read_i32` read one: `None` where
    /// fewer are left, where calamine panics.
    fn number(&mut self, width: usize) -> Option<u32> {
        let bytes = self.data.get(..width)?;
        self.data = &self.data[width..];
        Some(bytes.iter().rev().fold(0, |number, &byte| number << 8 | u32::from(byte)))
    }

    /// Skip *count* bytes, on into the CONTINUE records: `None` past them all.
    fn skip(&mut self, mut count: usize) -> Option<()> {
        while count > 0 {
            if self.data.is_empty() && !self.next() {
                return None;
            }
            let step = count.min(self.data.len());
            self.data = &self.data[step..];
            count -= step;
        }
        Some(())
    }

    /// Decode *count* characters into *out*, as calamine's `read_dbcs` does: a CONTINUE record's first byte is its
    /// characters' flags, each run decoded alone.
    fn characters(
        &mut self,
        encoding: &'static Encoding,
        mut count: usize,
        mut high: bool,
        out: &mut String,
    ) -> Option<()> {
        while count > 0 {
            let (read, used) = decode(encoding, self.data, count, high, out);
            self.data = &self.data[used..];
            count -= read;
            if count > 0 {
                if !self.next() {
                    return None;
                }
                high = *self.data.first()? & 0x1 != 0;
                self.data = &self.data[1..];
            }
        }
        Some(())
    }
}

/// Decode up to *count* characters of *data* into *out*, as calamine's `XlsEncoding::decode_to` decodes them, with a
/// high byte or without, and return the characters read and the bytes used.
fn decode(encoding: &'static Encoding, data: &[u8], count: usize, high: bool, out: &mut String) -> (usize, usize) {
    if high {
        let read = count.min(data.len() / 2);
        out.push_str(&encoding.decode(&data[..2 * read]).0);
        return (read, 2 * read);
    }
    let read = count.min(data.len());
    if encoding == UTF_16LE {
        out.extend(data[..read].iter().map(|&byte| char::from(byte)));
    } else {
        // A low byte alone, under another code page: calamine gives it a high byte of 0, as UTF-16's, and decodes both.
        let wide: Vec<u8> = data[..read].iter().flat_map(|&byte| [byte, 0]).collect();
        out.push_str(&encoding.decode(&wide).0);
    }
    (read, read)
}

/// The workbook stream calamine reads of *body*, by cfb as calamine 0.39's `Xls::new` reads it: the `Workbook` stream,
/// else the `Book` stream, read to its end; `None` where cfb cannot read one, which calamine refuses.
fn workbook(body: &[u8]) -> Option<Vec<u8>> {
    let mut file = cfb::CompoundFile::open(Cursor::new(body)).ok()?;
    let mut stream = file.open_stream("Workbook").or_else(|_| file.open_stream("Book")).ok()?;
    let mut out = Vec::new();
    stream.read_to_end(&mut out).ok()?;
    Some(out)
}

/// Refuse a compound document whose DIFAT lists a FAT sector twice, before cfb reads it, as cfb reads the DIFAT: the
/// header's 109 ids and its chain of DIFAT sectors, each one's ids but its last, which names the next, less the zeros
/// padding it past the header's ids and its count of FAT sectors and the free ids ending it; cfb reads each FAT sector
/// as often as it is listed, up to one past the document's sectors, which it refuses. A DIFAT cfb refuses as it reads
/// it is cfb's to refuse.
fn listed_once(body: &[u8]) -> Result<(), String> {
    let size: usize = match word(body, 26) {
        3 => 512,
        4 => 4096,
        _ => return Ok(()),
    };
    if body.len() < size {
        return Ok(());
    }
    let sectors = u32::try_from(body.len().div_ceil(size) - 1).unwrap_or(u32::MAX);
    let (mut difat, mut seen, mut sid) = (words(&body[76..512]).collect::<Vec<_>>(), HashSet::new(), double(body, 68));
    while sid != END_OF_CHAIN && sid != FREE {
        if sid > MAX_REGULAR || sid >= sectors || !seen.insert(sid) {
            return Ok(());
        }
        let at = (sid as usize + 1) * size;
        let Some((last, ids)) =
            body.get(at..at + size).map(|sector| words(sector).collect::<Vec<_>>()).and_then(|mut ids| {
                let last = ids.pop()?;
                Some((last, ids))
            })
        else {
            return Ok(());
        };
        if ids.iter().any(|&id| id != FREE && id > MAX_REGULAR) {
            return Ok(());
        }
        difat.extend(ids);
        sid = last;
    }
    let fats = double(body, 44) as usize;
    while difat.len() > 109 && difat.len() > fats && difat.last() == Some(&0) {
        difat.pop();
    }
    while difat.last() == Some(&FREE) {
        difat.pop();
    }
    let mut listed = HashSet::new();
    for id in difat {
        if id >= sectors {
            return Ok(()); // cfb refuses it, having read the sectors before it
        }
        if !listed.insert(id) {
            return Err(format!(
                "the body is not a readable Excel workbook: its DIFAT lists the FAT's sector {id} twice"
            ));
        }
    }
    Ok(())
}

/// The ids that end a chain, mark a sector free, and are the last of a regular sector.
const END_OF_CHAIN: u32 = 0xFFFF_FFFE;
const FREE: u32 = 0xFFFF_FFFF;
const MAX_REGULAR: u32 = 0xFFFF_FFFA;

/// The little-endian 16-bit word at *at* of *data*, 0 past its end.
fn word(data: &[u8], at: usize) -> u16 {
    data.get(at..at + 2).map_or(0, |bytes| u16::from_le_bytes([bytes[0], bytes[1]]))
}

/// The little-endian 32-bit word at *at* of *data*, 0 past its end.
fn double(data: &[u8], at: usize) -> u32 {
    data.get(at..at + 4).map_or(0, |bytes| u32::from_le_bytes([bytes[0], bytes[1], bytes[2], bytes[3]]))
}

/// *chunk*'s whole little-endian 32-bit words.
fn words(chunk: &[u8]) -> impl Iterator<Item = u32> + '_ {
    chunk.as_chunks::<4>().0.iter().map(|&bytes| u32::from_le_bytes(bytes))
}
