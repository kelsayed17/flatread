//! An `.xlsx`'s parts found and read as calamine finds and reads them, as it opens the workbook and reads a sheet
//! (calamine 0.36.1's `Xlsx::new` and `worksheet_cells_reader`), through its own zip and XML readers at their versions:
//! a bound read before calamine reads a part reads what calamine reads.
//!
//! calamine inflates each part it reads to its end, whatever size the zip declares for it: zip 8.6 inflates a deflated
//! entry to the end of its compressed bytes, its declared uncompressed size unread, and checks its CRC-32 only there.
//! So each part is held to the bytes it does inflate to, counted here before calamine reads it, and the shared strings
//! part to the strings it holds, each of which calamine builds. calamine also reserves room for as many shared strings
//! as the first `sst` element of `{xl_path}sharedStrings.xml` counts (its `uniqueCount`), unchecked, before it reads
//! one; `xl_path` is the folder of `_rels/.rels`' officeDocument. Each part is found as calamine's zip path lookup finds
//! it: its name lowercased, matched against the zip's names with `\` read as `/` and lowercased, the last of a name
//! listed twice so; else the name itself.

use std::borrow::Cow;
use std::collections::HashMap;
use std::io::{BufReader, Cursor, Read};

use calamine_xml::Reader;
use calamine_xml::escape::unescape;
use calamine_xml::events::{BytesStart, Event};
use zip::ZipArchive;

type Zip<'a> = ZipArchive<Cursor<&'a [u8]>>;
/// An attribute's value, where the element has it.
type Value<'e> = Option<&'e [u8]>;
/// A workbook's relationships by id, each its target and its type, as calamine reads them.
type Links = HashMap<Vec<u8>, (String, String)>;

/// How far an `.xlsx` is read: the most bytes a part calamine reads may inflate to, and the most shared strings.
#[derive(Clone, Copy)]
pub struct Limits {
    pub inflated: u64,
    pub strings: usize,
}

/// Deflate's greatest ratio, 1032 to 1 (a 258-byte copy in two bits): a part inflates to no more than so many times
/// its compressed bytes, so one that could not reach a bound is not inflated to check it.
const DEFLATE_RATIO: u64 = 1032;
/// The fewest bytes a shared string takes in its part, `<si/>`.
const LEAST_STRING: u64 = 5;

/// Check the parts calamine reads as it opens the `.xlsx` *body*, in turn, against *limits*, and return its sheets as
/// calamine pairs them, each its name and its part. A body calamine cannot open is calamine's to refuse: past the part
/// it fails on, it reads none.
pub fn open(body: &[u8], limits: Limits) -> Result<Vec<(String, String)>, String> {
    let Ok(mut zip) = ZipArchive::new(Cursor::new(body)) else {
        return Ok(Vec::new());
    };
    let names = names(&zip);
    inflated(&mut zip, &names, "_rels/.rels", limits, false)?;
    let Some(folder) = document_folder(&mut zip, &names) else {
        return Ok(Vec::new());
    };
    let strings = format!("{folder}sharedStrings.xml");
    if let Some(count) = unique_count(&mut zip, &names, &strings)
        && count > limits.strings
    {
        let most = limits.strings;
        return Err(format!(
            "the workbook's shared strings part counts {count} strings, past the {most} a workbook is read to"
        ));
    }
    inflated(&mut zip, &names, &strings, limits, true)?;
    inflated(&mut zip, &names, &format!("{folder}styles.xml"), limits, false)?;
    let links = format!("{folder}_rels/workbook.xml.rels");
    inflated(&mut zip, &names, &links, limits, false)?;
    let Some(links) = relationships(&mut zip, &names, &links) else {
        return Ok(Vec::new());
    };
    let book = format!("{folder}workbook.xml");
    inflated(&mut zip, &names, &book, limits, false)?;
    Ok(sheets(&mut zip, &names, &book, &folder, &links).unwrap_or_default())
}

/// Check the part of the sheet *name* of *sheets* (as [`open`] returned them) against *limits*, before calamine reads
/// it from *body*. A sheet they lack is refused: calamine names its sheets as they do.
pub fn sheet(body: &[u8], sheets: &[(String, String)], name: &str, limits: Limits) -> Result<(), String> {
    let Some((_, path)) = sheets.iter().find(|(sheet, _)| sheet == name) else {
        return Err(format!("the workbook's sheet '{name}' is no sheet its workbook part pairs with a part"));
    };
    let Ok(mut zip) = ZipArchive::new(Cursor::new(body)) else {
        return Ok(());
    };
    let names = names(&zip);
    inflated(&mut zip, &names, path, limits, false)
}

/// Inflate the part *path* to its end, as calamine would, refusing it past `limits.inflated` bytes or, for the shared
/// strings (*strings*), past `limits.strings` strings. A part that could not reach them is not inflated; one not found,
/// or that will not inflate, is calamine's to skip or refuse, at the same byte.
fn inflated(
    zip: &mut Zip<'_>,
    names: &HashMap<String, String>,
    path: &str,
    limits: Limits,
    strings: bool,
) -> Result<(), String> {
    let Some(mut part) = self::part(zip, names, path) else {
        return Ok(());
    };
    let most = part.compressed_size().saturating_mul(DEFLATE_RATIO);
    let most_strings = u64::try_from(limits.strings).unwrap_or(u64::MAX);
    if most <= limits.inflated && (!strings || most / LEAST_STRING <= most_strings) {
        return Ok(());
    }
    let (mut buf, mut size, mut items) = (vec![0; 1 << 16], 0_u64, Items::default());
    loop {
        let read = match part.read(&mut buf) {
            Ok(0) | Err(_) => return Ok(()),
            Ok(read) => read,
        };
        size += read as u64;
        if size > limits.inflated {
            let most = limits.inflated;
            return Err(format!("the workbook's part '{path}' inflates past the {most} bytes a part is read to"));
        }
        if strings {
            items.feed(&buf[..read]);
            if items.count > limits.strings {
                let most = limits.strings;
                return Err(format!(
                    "the workbook's shared strings part holds more than the {most} strings a workbook is read to"
                ));
            }
        }
    }
}

/// The shared strings a part holds, counted as it inflates: each `<` opening a name that is `si` or ends `:si`, a
/// string's start tag, so that no string calamine builds goes uncounted (one in a comment is counted too).
#[derive(Default)]
struct Items {
    count: usize,
    /// The name the last chunk ended inside: its last three bytes and its length.
    open: Option<([u8; 3], usize)>,
}

impl Items {
    fn feed(&mut self, mut chunk: &[u8]) {
        if let Some(name) = self.open.take() {
            let Some(end) = chunk.iter().position(|&byte| ends_name(byte)) else {
                self.open = Some(extend(name, chunk));
                return;
            };
            self.count += usize::from(is_string(extend(name, &chunk[..end])));
            chunk = &chunk[end..];
        }
        while let Some(at) = memchr::memchr(b'<', chunk) {
            let rest = &chunk[at + 1..];
            let Some(end) = rest.iter().position(|&byte| ends_name(byte)) else {
                self.open = Some(extend(([0; 3], 0), rest));
                return;
            };
            self.count += usize::from(is_string(extend(([0; 3], 0), &rest[..end])));
            chunk = &rest[end..];
        }
    }
}

/// Whether *byte* ends an element's name: a space, a `/` or a `>`.
fn ends_name(byte: u8) -> bool {
    byte.is_ascii_whitespace() || byte == b'/' || byte == b'>'
}

/// A name's last three bytes and its length, extended by *bytes*.
fn extend((mut last, length): ([u8; 3], usize), bytes: &[u8]) -> ([u8; 3], usize) {
    for &byte in &bytes[bytes.len().saturating_sub(3)..] {
        last = [last[1], last[2], byte];
    }
    (last, length + bytes.len())
}

/// Whether a name, by its last three bytes and its length, is `si` or ends `:si`.
fn is_string((last, length): ([u8; 3], usize)) -> bool {
    (length == 2 && last[1..] == *b"si") || (length > 2 && last == *b":si")
}

/// The count of shared strings calamine reserves room for in the part *path*: `None` where it reserves none (no part
/// or no count) or fails first.
fn unique_count(zip: &mut Zip<'_>, names: &HashMap<String, String>, path: &str) -> Option<usize> {
    let mut xml = xml_reader(part(zip, names, path)?);
    let mut buf = Vec::new();
    loop {
        buf.clear();
        match xml.read_event_into(&mut buf).ok()? {
            Event::Start(e) if e.local_name().as_ref() == b"sst" => {
                return atoi_simd::parse::<usize, true, false>(attribute(&e, b"uniqueCount")?).ok();
            }
            Event::Eof => return None,
            _ => {}
        }
    }
}

/// The folder of the officeDocument `_rels/.rels` names, the last of them, as calamine reads it: its target's text to
/// its last `/`, a leading `/` dropped.
fn document_folder(zip: &mut Zip<'_>, names: &HashMap<String, String>) -> Option<String> {
    let mut xml = xml_reader(part(zip, names, "_rels/.rels")?);
    let mut buf = Vec::new();
    loop {
        buf.clear();
        match xml.read_event_into(&mut buf).ok()? {
            Event::Start(e) if e.local_name().as_ref() == b"Relationships" => break,
            Event::Eof => return None,
            _ => {}
        }
    }
    let mut target = None;
    loop {
        buf.clear();
        match xml.read_event_into(&mut buf).ok()? {
            Event::Start(e) if e.local_name().as_ref() == b"Relationship" => {
                let [kind, to] = keyed(&e, [b"Type", b"Target"])?;
                if kind.is_some_and(|kind| kind.ends_with(b"/relationships/officeDocument"))
                    && let Some(to) = to
                {
                    target = Some(unescape(&xml.decoder().decode(to).ok()?).ok()?.into_owned());
                }
            }
            Event::End(e) if e.local_name().as_ref() == b"Relationships" => break,
            Event::Eof => return None,
            _ => {}
        }
    }
    let target = target?;
    let folder = target.rfind('/').map(|at| &target[..=at]).map(|folder| folder.strip_prefix('/').unwrap_or(folder));
    Some(folder.unwrap_or("").to_owned())
}

/// The workbook's relationships in the part *path*, as calamine's `read_relationships` reads them: by id, each its
/// target and its type, decoded; `None` where calamine fails.
fn relationships(zip: &mut Zip<'_>, names: &HashMap<String, String>, path: &str) -> Option<Links> {
    let mut xml = xml_reader(part(zip, names, path)?);
    let (mut buf, mut links) = (Vec::new(), HashMap::new());
    loop {
        buf.clear();
        match xml.read_event_into(&mut buf).ok()? {
            Event::Start(e) if e.local_name().as_ref() == b"Relationship" => {
                let [id, kind, target] = keyed(&e, [b"Id", b"Type", b"Target"])?;
                if let Some(id) = id {
                    let decoder = xml.decoder();
                    let text = |value: Value<'_>| match value {
                        Some(value) => decoder.decode(value).ok().map(Cow::into_owned),
                        None => Some(String::new()),
                    };
                    links.insert(id.to_vec(), (text(target)?, text(kind)?));
                }
            }
            Event::End(e) if e.local_name().as_ref() == b"Relationships" => return Some(links),
            Event::Eof => return None,
            _ => {}
        }
    }
}

/// The sheets of the workbook part *path*, as calamine's `read_workbook` pairs them, each its name and its part: the
/// part its relationship targets, from the root where it opens with `/`, else from *folder*. `None` where calamine
/// fails; where it reads a sheet calamine would refuse (a state or a type it lacks), it opens none either.
fn sheets(
    zip: &mut Zip<'_>,
    names: &HashMap<String, String>,
    path: &str,
    folder: &str,
    links: &Links,
) -> Option<Vec<(String, String)>> {
    let Some(part) = part(zip, names, path) else {
        return Some(Vec::new()); // calamine reads no sheet
    };
    let mut xml = xml_reader(part);
    let (mut buf, mut sheets) = (Vec::new(), Vec::new());
    loop {
        buf.clear();
        match xml.read_event_into(&mut buf).ok()? {
            Event::Start(e) if e.local_name().as_ref() == b"sheet" => {
                let (mut name, mut id) = (String::new(), Vec::new());
                for item in Attributes::new(e.attributes_raw()) {
                    match item? {
                        (b"name", value) => name = unescape(&xml.decoder().decode(value).ok()?).ok()?.into_owned(),
                        (b"state", _) => {}
                        (key, value) if local_name_is(key, b"id") => id = value.to_vec(),
                        _ => {}
                    }
                }
                let (target, _) = links.get(&id)?;
                let part = target.strip_prefix('/').map_or_else(|| format!("{folder}{target}"), str::to_owned);
                sheets.push((name, part));
            }
            Event::Start(e) if e.local_name().as_ref() == b"definedName" && attribute(&e, b"name").is_some() => {
                // calamine reads a defined name's text to its end, as no element of the workbook's
                let end = e.name().as_ref().to_vec();
                let mut text = Vec::new();
                loop {
                    match xml.read_event_into(&mut text).ok()? {
                        Event::End(closed) if closed.name().as_ref() == end => break,
                        Event::Eof => return None,
                        _ => {}
                    }
                }
            }
            Event::End(e) if e.local_name().as_ref() == b"workbook" => return Some(sheets),
            Event::Eof => return None,
            _ => {}
        }
    }
}

/// The zip's names, each by its key in calamine's lookup: `\` read as `/`, lowercased, the last of a key kept.
fn names(zip: &Zip<'_>) -> HashMap<String, String> {
    zip.file_names().map(|name| (name.replace('\\', "/").to_ascii_lowercase(), name.to_owned())).collect()
}

/// The part *path* of the zip, as calamine finds it: by its lowercased name's key, else by the name itself.
fn part<'z, 'a>(
    zip: &'z mut Zip<'a>,
    names: &HashMap<String, String>,
    path: &str,
) -> Option<zip::read::ZipFile<'z, Cursor<&'a [u8]>>> {
    let name = names.get(&path.to_ascii_lowercase()).map_or(path, String::as_str);
    zip.by_name(name).ok()
}

/// An XML reader of *part*, configured as calamine configures its own.
fn xml_reader<R: Read>(part: R) -> Reader<BufReader<R>> {
    let mut xml = Reader::from_reader(BufReader::new(part));
    let config = xml.config_mut();
    config.check_end_names = false;
    config.trim_text(false);
    config.check_comments = false;
    config.expand_empty_elements = true;
    xml
}

/// Whether the attribute *key*'s local name is *local*: it, or it after a prefix and a `:` (`r:id`).
fn local_name_is(key: &[u8], local: &[u8]) -> bool {
    key == local || key.strip_suffix(local).is_some_and(|prefix| prefix.last() == Some(&b':'))
}

/// The value of *e*'s first attribute keyed *key*, as calamine's `raw_attr` reads it: `None` for none, or for a
/// malformed attribute before it, which calamine fails on.
fn attribute<'e>(e: &'e BytesStart<'_>, key: &[u8]) -> Value<'e> {
    for item in Attributes::new(e.attributes_raw()) {
        let (found, value) = item?;
        if found == key {
            return Some(value);
        }
    }
    None
}

/// The values of *e*'s attributes *keys*, as calamine's `get_attrs!` reads them: it stops once it has counted as many
/// as there are keys, so a key written twice is counted twice. `None` for a malformed attribute first, which calamine
/// fails on.
fn keyed<'e, const N: usize>(e: &'e BytesStart<'_>, keys: [&[u8]; N]) -> Option<[Value<'e>; N]> {
    let (mut values, mut found) = ([None; N], 0);
    for item in Attributes::new(e.attributes_raw()) {
        let (key, value) = item?;
        if let Some(at) = keys.iter().position(|&wanted| wanted == key) {
            values[at] = Some(value);
            found += 1;
        }
        if found == N {
            break;
        }
    }
    Some(values)
}

/// An element's attributes as calamine's `RawAttrIter` reads them: each key, to its `=` and trimmed, and its quoted
/// value; `None` for a key with no `=` or a value with no quote, after which there are no more.
struct Attributes<'a> {
    raw: &'a [u8],
    at: usize,
}

impl<'a> Attributes<'a> {
    fn new(raw: &'a [u8]) -> Self {
        Self { raw, at: 0 }
    }
}

impl<'a> Iterator for Attributes<'a> {
    type Item = Option<(&'a [u8], &'a [u8])>;

    fn next(&mut self) -> Option<Self::Item> {
        let (raw, mut at) = (self.raw, self.at);
        while raw.get(at).is_some_and(u8::is_ascii_whitespace) {
            at += 1;
        }
        if at >= raw.len() {
            self.at = at;
            return None;
        }
        let start = at;
        while raw.get(at).is_some_and(|&byte| byte != b'=') {
            at += 1;
        }
        self.at = raw.len(); // a malformed attribute ends them
        if at >= raw.len() {
            return Some(None);
        }
        let key = raw[start..at].trim_ascii_end();
        at += 1;
        while raw.get(at).is_some_and(u8::is_ascii_whitespace) {
            at += 1;
        }
        let Some(&quote) = raw.get(at).filter(|&&quote| quote == b'"' || quote == b'\'') else {
            return Some(None);
        };
        let start = at + 1;
        let end = raw[start..].iter().position(|&byte| byte == quote).map_or(raw.len(), |length| start + length);
        self.at = (end + 1).min(raw.len());
        Some(Some((key, &raw[start..end])))
    }
}
