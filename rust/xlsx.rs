//! An `.xlsx`'s parts found and read as calamine finds and reads them, as it opens the workbook and reads a sheet
//! (calamine 0.38.0's `Xlsx::new` and `worksheet_cells_reader`), through its own zip and XML readers at their versions:
//! a bound read before calamine reads a part reads what calamine reads.
//!
//! zip 9 holds each part calamine reads to the size its zip declares, failing a read past it, so a part is held to
//! that size, and the shared strings part to the strings it could hold, each of which calamine builds: past what its
//! size could hold, they are counted as it inflates. calamine also reserves room for as many shared strings as the
//! first `sst` element of `{xl_path}sharedStrings.xml` counts (its `uniqueCount`), unchecked, before it reads one;
//! `xl_path` is the folder of `_rels/.rels`' officeDocument, whose name is the workbook part's. Each part is found as
//! calamine's zip path lookup finds it: its name lowercased, matched against the zip's names with `\` read as `/` and
//! lowercased, the last of a name listed twice so; else the name itself.

use std::collections::HashMap;
use std::io::{BufReader, Cursor, Read};
use std::sync::Arc;

use quick_xml::Reader;
use quick_xml::escape::unescape;
use quick_xml::events::{BytesStart, Event};
use zip::ZipArchive;

type Zip = ZipArchive<Cursor<Arc<[u8]>>>;
/// An attribute's value, where the element has it.
type Value<'e> = Option<&'e str>;
/// A workbook's relationships by id, each its target and its type, as calamine reads them.
type Links = HashMap<String, (String, String)>;
/// A zip's names, each by its key in calamine's lookup; and a workbook's sheets, each its name and its part.
type Names = HashMap<String, String>;
type Sheets = Vec<(String, String)>;

/// How far an `.xlsx` is read: the most bytes a part calamine reads may inflate to, and the most shared strings.
#[derive(Clone, Copy)]
pub struct Limits {
    pub inflated: u64,
    pub strings: usize,
}

/// The fewest bytes a shared string takes in its part, `<si/>`.
const LEAST_STRING: u64 = 5;

/// An `.xlsx`'s zip as [`open`] read it, its names keyed as calamine looks them up, and its sheets as calamine pairs
/// them, each its name and its part: kept, so each sheet's part is checked in the zip read once. None where calamine
/// pairs no sheet with a part.
pub struct Opened(Option<(Zip, Names, Sheets)>);

/// Check the parts calamine reads as it opens the `.xlsx` *body*, in turn, against *limits*, and return its zip and
/// sheets. A body calamine cannot open is calamine's to refuse: past the part it fails on, it reads none.
pub fn open(body: &Arc<[u8]>, limits: Limits) -> Result<Opened, String> {
    let Ok(mut zip) = ZipArchive::new(Cursor::new(Arc::clone(body))) else {
        return Ok(Opened(None));
    };
    let Some(names) = names(&zip) else {
        return Ok(Opened(None));
    };
    checked(&mut zip, &names, "_rels/.rels", limits, false)?;
    let Some((folder, workbook)) = document(&mut zip, &names) else {
        return Ok(Opened(None));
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
    checked(&mut zip, &names, &strings, limits, true)?;
    // calamine reads the theme before the styles, for their colors, and falls back to its own where it cannot.
    checked(&mut zip, &names, &format!("{folder}theme/theme1.xml"), limits, false)?;
    checked(&mut zip, &names, &format!("{folder}styles.xml"), limits, false)?;
    let links = format!("{folder}_rels/{workbook}.rels");
    checked(&mut zip, &names, &links, limits, false)?;
    let Some(links) = relationships(&mut zip, &names, &links) else {
        return Ok(Opened(None));
    };
    let book = format!("{folder}{workbook}");
    checked(&mut zip, &names, &book, limits, false)?;
    let sheets = sheets(&mut zip, &names, &book, &folder, &links).unwrap_or_default();
    Ok(Opened(Some((zip, names, sheets))))
}

/// Check the part of the sheet *name* of the workbook *opened* against *limits*, before calamine reads it. A sheet its
/// workbook part pairs with no part is refused: calamine names its sheets as it does.
pub fn sheet(opened: &mut Opened, name: &str, limits: Limits) -> Result<(), String> {
    let found = match &mut opened.0 {
        Some((zip, names, sheets)) => {
            sheets.iter().find(|(sheet, _)| sheet == name).map(|(_, path)| (zip, names, path))
        }
        None => None,
    };
    let Some((zip, names, path)) = found else {
        return Err(format!("the workbook's sheet '{name}' is no sheet its workbook part pairs with a part"));
    };
    checked(zip, names, path, limits, false)
}

/// Check the part *path*, refusing it past `limits.inflated` bytes, the size its zip declares, to which zip 9 holds
/// calamine's read of it; and, for the shared strings (*strings*), past `limits.strings` strings, counted as it
/// inflates where its size could hold more. A part not found, or that will not inflate, is calamine's to skip or
/// refuse, at the same byte.
fn checked(
    zip: &mut Zip,
    names: &HashMap<String, String>,
    path: &str,
    limits: Limits,
    strings: bool,
) -> Result<(), String> {
    let Some(mut part) = self::part(zip, names, path) else {
        return Ok(());
    };
    let (size, most) = (part.size(), limits.inflated);
    if size > most {
        return Err(format!(
            "the workbook's part '{path}' inflates to {size} bytes, past the {most} a part is read to"
        ));
    }
    if !strings || size / LEAST_STRING <= u64::try_from(limits.strings).unwrap_or(u64::MAX) {
        return Ok(());
    }
    let (mut buf, mut items) = (vec![0; 1 << 16], Items::default());
    loop {
        let read = match part.read(&mut buf) {
            Ok(0) | Err(_) => return Ok(()),
            Ok(read) => read,
        };
        items.feed(&buf[..read]);
        if items.count > limits.strings {
            let most = limits.strings;
            return Err(format!(
                "the workbook's shared strings part holds more than the {most} strings a workbook is read to"
            ));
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
fn unique_count(zip: &mut Zip, names: &HashMap<String, String>, path: &str) -> Option<usize> {
    let mut xml = xml_reader(part(zip, names, path)?);
    let mut buf = Vec::new();
    loop {
        buf.clear();
        match xml.read_event_into(&mut buf).ok()? {
            Event::Start(e) if e.local_name().as_ref() == "sst" => {
                return atoi_simd::parse::<usize, true, false>(attribute(&e, "uniqueCount")?.as_bytes()).ok();
            }
            Event::Eof => return None,
            _ => {}
        }
    }
}

/// The folder and the name of the workbook part `_rels/.rels`' officeDocument names, the last of them, as calamine
/// reads it: its target to its last `/`, a leading `/` dropped, and the rest, `workbook.xml` where there is none.
fn document(zip: &mut Zip, names: &HashMap<String, String>) -> Option<(String, String)> {
    let mut xml = xml_reader(part(zip, names, "_rels/.rels")?);
    let mut buf = Vec::new();
    loop {
        buf.clear();
        match xml.read_event_into(&mut buf).ok()? {
            Event::Start(e) if e.local_name().as_ref() == "Relationships" => break,
            Event::Eof => return None,
            _ => {}
        }
    }
    let mut target = None;
    loop {
        buf.clear();
        match xml.read_event_into(&mut buf).ok()? {
            Event::Start(e) if e.local_name().as_ref() == "Relationship" => {
                let [kind, to] = keyed(&e, ["Type", "Target"])?;
                if kind.is_some_and(|kind| kind.ends_with("/relationships/officeDocument"))
                    && let Some(to) = to
                {
                    target = Some(unescape(to).ok()?.into_owned());
                }
            }
            Event::End(e) if e.local_name().as_ref() == "Relationships" => break,
            Event::Eof => return None,
            _ => {}
        }
    }
    let target = target?;
    let (folder, name) = target.rfind('/').map_or(("", target.as_str()), |at| target.split_at(at + 1));
    let name = if name.is_empty() { "workbook.xml" } else { name };
    Some((folder.strip_prefix('/').unwrap_or(folder).to_owned(), name.to_owned()))
}

/// The workbook's relationships in the part *path*, as calamine's `read_relationships` reads them: by id, each its
/// target and its type, as written; `None` where calamine fails.
fn relationships(zip: &mut Zip, names: &HashMap<String, String>, path: &str) -> Option<Links> {
    let mut xml = xml_reader(part(zip, names, path)?);
    let (mut buf, mut links) = (Vec::new(), HashMap::new());
    loop {
        buf.clear();
        match xml.read_event_into(&mut buf).ok()? {
            Event::Start(e) if e.local_name().as_ref() == "Relationship" => {
                let [id, kind, target] = keyed(&e, ["Id", "Type", "Target"])?;
                if let Some(id) = id {
                    let (target, kind) = (target.unwrap_or_default(), kind.unwrap_or_default());
                    links.insert(id.to_owned(), (target.to_owned(), kind.to_owned()));
                }
            }
            Event::End(e) if e.local_name().as_ref() == "Relationships" => return Some(links),
            Event::Eof => return None,
            _ => {}
        }
    }
}

/// The sheets of the workbook part *path*, as calamine's `read_workbook` pairs them, each its name and its part: the
/// part its relationship targets, from the root where it opens with `/`, else from *folder*. `None` where calamine
/// fails; where it reads a sheet calamine would refuse (a state or a type it lacks), it opens none either.
fn sheets(
    zip: &mut Zip,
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
            Event::Start(e) if e.local_name().as_ref() == "sheet" => {
                let (mut name, mut id) = (String::new(), "");
                for item in Attributes::new(e.attributes_raw()) {
                    match item? {
                        ("name", value) => name = unescape(value).ok()?.into_owned(),
                        ("state", _) => {}
                        (key, value) if local_name_is(key, "id") => id = value,
                        _ => {}
                    }
                }
                let (target, _) = links.get(id)?;
                let part = target.strip_prefix('/').map_or_else(|| format!("{folder}{target}"), str::to_owned);
                sheets.push((name, part));
            }
            Event::Start(e) if e.local_name().as_ref() == "definedName" && attribute(&e, "name").is_some() => {
                // calamine reads a defined name's text to its end, as no element of the workbook's
                let end = e.name().as_ref().to_owned();
                let mut text = Vec::new();
                loop {
                    match xml.read_event_into(&mut text).ok()? {
                        Event::End(closed) if closed.name().as_ref() == end => break,
                        Event::Eof => return None,
                        _ => {}
                    }
                }
            }
            Event::End(e) if e.local_name().as_ref() == "workbook" => return Some(sheets),
            Event::Eof => return None,
            _ => {}
        }
    }
}

/// The zip's names, each by its key in calamine's lookup: `\` read as `/`, lowercased, the last of a key kept; `None`
/// for a name the zip cannot read, which calamine fails on.
fn names(zip: &Zip) -> Option<HashMap<String, String>> {
    zip.file_names()
        .map(|name| name.ok().map(|name| (name.replace('\\', "/").to_ascii_lowercase(), name.into_owned())))
        .collect()
}

/// The part *path* of the zip, as calamine finds it: by its lowercased name's key, else by the name itself.
fn part<'z>(
    zip: &'z mut Zip,
    names: &HashMap<String, String>,
    path: &str,
) -> Option<zip::read::ZipFile<'z, Cursor<Arc<[u8]>>>> {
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
fn local_name_is(key: &str, local: &str) -> bool {
    key == local || key.strip_suffix(local).is_some_and(|prefix| prefix.ends_with(':'))
}

/// The value of *e*'s first attribute keyed *key*, as calamine's `raw_attr` reads it: `None` for none, or for a
/// malformed attribute before it, which calamine fails on.
fn attribute<'e>(e: &'e BytesStart<'_>, key: &str) -> Value<'e> {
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
fn keyed<'e, const N: usize>(e: &'e BytesStart<'_>, keys: [&str; N]) -> Option<[Value<'e>; N]> {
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
    raw: &'a str,
    at: usize,
}

impl<'a> Attributes<'a> {
    fn new(raw: &'a str) -> Self {
        Self { raw, at: 0 }
    }
}

impl<'a> Iterator for Attributes<'a> {
    type Item = Option<(&'a str, &'a str)>;

    fn next(&mut self) -> Option<Self::Item> {
        let (raw, bytes, mut at) = (self.raw, self.raw.as_bytes(), self.at);
        while bytes.get(at).is_some_and(u8::is_ascii_whitespace) {
            at += 1;
        }
        if at >= bytes.len() {
            self.at = at;
            return None;
        }
        let start = at;
        while bytes.get(at).is_some_and(|&byte| byte != b'=') {
            at += 1;
        }
        self.at = bytes.len(); // a malformed attribute ends them
        if at >= bytes.len() {
            return Some(None);
        }
        let key = raw[start..at].trim_ascii_end();
        at += 1;
        while bytes.get(at).is_some_and(u8::is_ascii_whitespace) {
            at += 1;
        }
        let Some(&quote) = bytes.get(at).filter(|&&quote| quote == b'"' || quote == b'\'') else {
            return Some(None);
        };
        let start = at + 1;
        let end = bytes[start..].iter().position(|&byte| byte == quote).map_or(bytes.len(), |length| start + length);
        self.at = (end + 1).min(bytes.len());
        Some(Some((key, &raw[start..end])))
    }
}
