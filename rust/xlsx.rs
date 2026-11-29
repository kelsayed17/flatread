//! An `.xlsx`'s parts found as calamine finds them as it opens the workbook (`Xlsx::new`, calamine 0.36.1), through
//! its own zip and XML readers at their versions: a bound read before calamine opens a body reads what calamine reads.
//!
//! calamine reserves room for as many shared strings as the first `sst` element of `{xl_path}sharedStrings.xml` counts
//! (its `uniqueCount`), unchecked, before it reads one; `xl_path` is the folder of `_rels/.rels`' officeDocument. Each
//! part is found as calamine's zip path lookup finds it: its name lowercased, matched against the zip's names with `\`
//! read as `/` and lowercased, the last of a name listed twice so; else the name itself.

use std::collections::HashMap;
use std::io::{BufReader, Cursor, Read};

use calamine_xml::Reader;
use calamine_xml::escape::unescape;
use calamine_xml::events::{BytesStart, Event};
use zip::ZipArchive;

type Zip<'a> = ZipArchive<Cursor<&'a [u8]>>;
/// An attribute's value, where the element has it.
type Value<'e> = Option<&'e [u8]>;

/// The count of shared strings calamine reserves room for as it opens the `.xlsx` *body*: `None` where it reserves
/// none (no part or no count) or fails first.
pub fn shared_strings(body: &[u8]) -> Option<usize> {
    let mut zip = ZipArchive::new(Cursor::new(body)).ok()?;
    let names = names(&zip);
    let folder = document_folder(&mut zip, &names)?;
    let mut xml = xml_reader(part(&mut zip, &names, &format!("{folder}sharedStrings.xml"))?);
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
                let (kind, to) = type_and_target(&e)?;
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

/// A Relationship's `Type` and `Target`, as calamine's `get_attrs!` reads them: it stops at the second of either
/// key, so a key written twice is counted twice. `None` for a malformed attribute before, which calamine fails on.
fn type_and_target<'e>(e: &'e BytesStart<'_>) -> Option<(Value<'e>, Value<'e>)> {
    let (mut kind, mut target, mut found) = (None, None, 0);
    for item in Attributes::new(e.attributes_raw()) {
        match item? {
            (b"Type", value) => (kind, found) = (Some(value), found + 1),
            (b"Target", value) => (target, found) = (Some(value), found + 1),
            _ => {}
        }
        if found == 2 {
            break;
        }
    }
    Some((kind, target))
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
