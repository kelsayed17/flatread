//! XML 1.0 read from a Python stream as libxml2 reads it strictly, the parser lxml built flatread's XML readers on:
//! quick-xml splits the markup, and this module refuses what libxml2 refuses that quick-xml lets through.
//!
//! A document is UTF-8 (a byte order mark off, a declaration naming no other encoding) and declares no document type.
//! It holds one root element, and outside it only whitespace, comments and processing instructions. Its names are
//! XML names, its elements nest at most 256 deep, its attributes stand apart and each is written once, its references
//! are XML's five entities and the characters it allows, and its text holds no character XML refuses and no `]]>`.
//! Text is read with each line end as LF, an attribute's value with each whitespace character as a space.
//!
//! Namespaces are resolved as libxml2 resolves them, faults and all: a prefix bound to no namespace leaves its name
//! `prefix:local` in none, and a binding XML forbids is dropped. Such a fault (and a name of two colons, or an
//! attribute written twice under two prefixes of one namespace) is noted and the parse goes on, as libxml2's does; the
//! document's first fault is the one raised, where the parse ends or at the next fault that ends it, as lxml raised
//! it. Every other fault ends the parse where it stands.

use std::borrow::Cow;
use std::fmt;
use std::io::{self, BufRead, Read};
use std::ops::Range;

use pyo3::prelude::*;
use pyo3::pybacked::PyBackedBytes;
use pyo3::types::PyBytes;
use quick_xml::encoding::EncodingError;
use quick_xml::errors::{Error, IllFormedError, SyntaxError};
use quick_xml::events::Event;
use quick_xml::reader::Reader;

/// The namespaces XML reserves (Namespaces in XML 1.0, section 3): `xml`'s, bound in every document, and `xmlns`'.
const XML: &str = "http://www.w3.org/XML/1998/namespace";
const XMLNS: &str = "http://www.w3.org/2000/xmlns/";

/// The deepest libxml2 nests elements without `XML_PARSE_HUGE` (lxml's `huge_tree=False`), the root at 1.
const DEPTH: usize = 256;

/// The bytes asked of the stream at a time.
const CHUNK: usize = 1 << 16;

/// UTF-8's byte order mark, which quick-xml drops from a document's start.
const UTF8_BOM: &[u8] = b"\xEF\xBB\xBF";

/// Where in a document a byte stands: its line (from 1) and column (in bytes, from 1), as libxml2 counts them.
#[derive(Clone, Copy)]
struct Position {
    line: u64,
    column: u64,
}

impl fmt::Display for Position {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "line {}, column {}", self.line, self.column)
    }
}

/// Where the node a [`Source`] reads starts, found as it is written into an error.
struct Marked<'s>(&'s Source);

impl fmt::Display for Marked<'_> {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        self.0.marked().fmt(f)
    }
}

/// What a fault of a document's XML is, for the error that names it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    /// The document ends inside its root element, or before it: it was cut.
    Cut,
    /// Bytes that are not UTF-8.
    Undecoded,
    /// Any other.
    Other,
}

/// Why a document's read stopped short of its end.
pub enum Stop {
    /// The stream raised, its error raised as it is.
    Python(PyErr),
    /// The read reached the stream's fence ([`Source::fence`]) with bytes beyond it.
    Fence,
    /// The document holds nothing but whitespace (and a byte order mark).
    Empty,
    /// The document is not well-formed XML: the kind of fault, and its words (where it stands among them).
    Malformed(Kind, String),
    /// The document declares a document type, which is not read: its entities and its attributes' types would change
    /// what its text and attributes read as.
    Doctype,
    /// The document declares an encoding other than UTF-8, the one it is read in.
    Encoding(String),
}

/// A Python stream (an object whose `read(size)` returns bytes) read a chunk at a time, as quick-xml asks for bytes.
///
/// Its lines are counted a chunk at a time, and a byte's place found where an error names it: the node read is
/// marked where it starts, its place kept if the chunk it starts in is let go before it ends.
pub struct Source {
    stream: Py<PyAny>,
    chunk: Option<PyBackedBytes>,
    at: usize,
    ended: bool,
    /// The bytes consumed.
    offset: u64,
    /// Where the chunk held starts, and the line it starts on and where that line starts.
    start: u64,
    line: u64,
    line_start: u64,
    /// Where the node read starts, and its place where the chunk it starts in was let go.
    mark: u64,
    marked: Option<Position>,
    /// Whether the chunk held holds a byte XML may refuse ([`flagged`]), and whether one read since the mark does.
    flagged_chunk: bool,
    flagged: bool,
    /// No byte past this offset is read: a read that would raises [`Stop::Fence`], one that ends there does not.
    pub fence: Option<u64>,
    stop: Option<Stop>,
}

impl Source {
    pub fn new(stream: Py<PyAny>) -> Self {
        Self {
            stream,
            chunk: None,
            at: 0,
            ended: false,
            offset: 0,
            start: 0,
            line: 1,
            line_start: 0,
            mark: 0,
            marked: None,
            flagged_chunk: false,
            flagged: false,
            fence: None,
            stop: None,
        }
    }

    /// The bytes consumed.
    pub fn offset(&self) -> u64 {
        self.offset
    }

    /// Mark where the next node starts.
    fn begin(&mut self) {
        self.mark = self.offset;
        self.marked = None;
        self.flagged = self.flagged_chunk;
    }

    /// The place of *offset*, a byte of the chunk held (or the one past its end).
    fn place(&self, offset: u64) -> Position {
        let held = self.chunk.as_deref().unwrap_or_default();
        let before = &held[..usize::try_from(offset - self.start).expect("a byte of the chunk held")];
        let (line, line_start) = match memchr::memrchr(b'\n', before) {
            Some(last) => (self.line + memchr::memchr_iter(b'\n', before).count() as u64, self.start + last as u64 + 1),
            None => (self.line, self.line_start),
        };
        Position { line, column: offset - line_start + 1 }
    }

    /// Where the node read starts.
    fn marked(&self) -> Position {
        self.marked.unwrap_or_else(|| self.place(self.mark))
    }

    /// Where the bytes consumed end.
    fn position(&self) -> Position {
        self.place(self.offset)
    }

    /// Let the chunk held go, read whole: its lines counted, and the mark placed if it stands in it.
    fn let_go(&mut self) {
        if self.marked.is_none() {
            self.marked = Some(self.place(self.mark));
        }
        let end = self.place(self.offset);
        (self.line, self.line_start) = (end.line, self.offset + 1 - end.column);
        self.start = self.offset;
    }

    fn fail(&mut self, stop: Stop) -> io::Error {
        self.stop = Some(stop);
        io::Error::other("the read stopped")
    }

    fn read_chunk(&mut self) -> io::Result<()> {
        if self.chunk.is_some() {
            self.let_go();
        }
        let read = Python::attach(|py| {
            let stream = self.stream.bind(py);
            let mut chunk = stream.call_method1("read", (CHUNK,))?.extract::<PyBackedBytes>()?;
            // The stream's first bytes are read until a byte order mark would show whole: quick-xml looks once.
            if self.offset == 0 && !chunk.is_empty() && chunk.len() < UTF8_BOM.len() {
                let mut start = chunk.to_vec();
                while start.len() < UTF8_BOM.len() {
                    let more = stream.call_method1("read", (CHUNK,))?.extract::<PyBackedBytes>()?;
                    if more.is_empty() {
                        break;
                    }
                    start.extend_from_slice(&more);
                }
                chunk = PyBytes::new(py, &start).into();
            }
            self.chunk = Some(chunk); // the chunk before is dropped here, attached
            Ok::<_, PyErr>(())
        });
        if let Err(e) = read {
            return Err(self.fail(Stop::Python(e)));
        }
        // quick-xml, built with the encoding feature calamine asks of it, drops a UTF-16 byte order mark as it drops
        // UTF-8's, where it read none as UTF-8: one is refused as the bytes that are not UTF-8 it is.
        if self.offset == 0
            && self
                .chunk
                .as_deref()
                .is_some_and(|chunk| chunk.starts_with(b"\xFF\xFE") || chunk.starts_with(b"\xFE\xFF"))
        {
            let at = self.place(0);
            return Err(self.fail(Stop::Malformed(Kind::Undecoded, format!("bytes that are not UTF-8, {at}"))));
        }
        self.at = 0;
        self.ended = self.chunk.as_ref().is_some_and(|chunk| chunk.is_empty());
        self.flagged_chunk = self.chunk.as_deref().is_some_and(flagged);
        self.flagged |= self.flagged_chunk;
        Ok(())
    }
}

impl Read for Source {
    fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
        let available = self.fill_buf()?;
        let n = available.len().min(out.len());
        out[..n].copy_from_slice(&available[..n]);
        self.consume(n);
        Ok(n)
    }
}

impl BufRead for Source {
    fn fill_buf(&mut self) -> io::Result<&[u8]> {
        if !self.ended && self.chunk.as_ref().is_none_or(|chunk| self.at == chunk.len()) {
            self.read_chunk()?;
        }
        let held = self.chunk.as_ref().map_or(0, |chunk| chunk.len() - self.at);
        let room = self.fence.map_or(u64::MAX, |fence| fence.saturating_sub(self.offset));
        if held > 0 && room == 0 {
            return Err(self.fail(Stop::Fence));
        }
        let shown = held.min(usize::try_from(room).unwrap_or(usize::MAX));
        Ok(self.chunk.as_ref().map_or(&[][..], |chunk| &chunk[self.at..self.at + shown]))
    }

    fn consume(&mut self, n: usize) {
        self.at += n;
        self.offset += n as u64;
    }
}

/// An element's or an attribute's name, resolved: its namespace (where it is in one), prefix and local name.
#[derive(Clone, Copy)]
pub struct Name<'d> {
    pub ns: Option<&'d str>,
    pub prefix: Option<&'d str>,
    pub local: &'d str,
}

impl Name<'_> {
    /// Whether the name is the namespace *ns*'s local name *local*.
    pub fn is(&self, (ns, local): (&str, &str)) -> bool {
        self.local == local && self.ns == Some(ns)
    }

    /// Whether lxml writes the name *tag*, as [`Name::tag`] writes it, compared with no string made.
    pub fn writes(&self, tag: &str) -> bool {
        let local = match (self.ns, self.prefix) {
            (Some(ns), _) => tag.strip_prefix('{').and_then(|rest| rest.strip_prefix(ns)?.strip_prefix('}')),
            (None, Some(prefix)) => tag.strip_prefix(prefix).and_then(|rest| rest.strip_prefix(':')),
            (None, None) => Some(tag),
        };
        local == Some(self.local)
    }

    /// The name as lxml writes it: `{namespace}local`, `prefix:local` for a prefix bound to no namespace, or `local`.
    pub fn tag(&self) -> String {
        match (self.ns, self.prefix) {
            (Some(ns), _) => format!("{{{ns}}}{}", self.local),
            (None, Some(prefix)) => format!("{prefix}:{}", self.local),
            (None, None) => self.local.to_string(),
        }
    }
}

/// An attribute of the element read: ranges of its tag's text.
struct Attr {
    name: Range<usize>,
    /// The prefix's length, where the name has one.
    prefix: Option<usize>,
    value: Range<usize>,
    /// The value holds a reference or whitespace other than spaces: it is read normalized.
    escaped: bool,
    /// The binding of its prefix, where one is bound.
    binding: Option<usize>,
    /// A namespace declaration (`xmlns`, `xmlns:p`), no attribute of the element's.
    declaration: bool,
}

/// A namespace a prefix (`""` the default namespace) is bound to, `""` for none (`xmlns=""`).
struct Binding {
    prefix: String,
    uri: String,
}

/// An element's start: its name, and its attributes (its namespace declarations aside).
pub struct Element<'d> {
    pub name: Name<'d>,
    text: &'d str,
    attributes: &'d [Attr],
    bindings: &'d [Binding],
}

/// An attribute: its name, and its value as written.
pub struct Attribute<'d> {
    pub name: Name<'d>,
    raw: &'d str,
    escaped: bool,
}

impl<'d> Attribute<'d> {
    /// The value as XML reads it: each reference its character, each tab, LF, CR and CRLF a space.
    pub fn value(&self) -> Cow<'d, str> {
        if self.escaped { Cow::Owned(normalized(self.raw)) } else { Cow::Borrowed(self.raw) }
    }
}

impl<'d> Element<'d> {
    /// The element's attributes, in the order written.
    pub fn attributes(&self) -> impl Iterator<Item = Attribute<'d>> + '_ {
        self.attributes.iter().filter(|attr| !attr.declaration).map(|attr| {
            let name = &self.text[attr.name.clone()];
            let ns = attr.binding.map(|at| self.bindings[at].uri.as_str());
            let (prefix, local) = match attr.prefix {
                Some(len) => (Some(&name[..len]), &name[len + 1..]),
                None => (None, name),
            };
            Attribute { name: Name { ns, prefix, local }, raw: &self.text[attr.value.clone()], escaped: attr.escaped }
        })
    }
}

/// A piece of a document, as [`Document::next`] reads it.
pub enum Node<'d> {
    /// An element's start; [`Node::End`] follows its content.
    Start(Element<'d>),
    End,
    /// Character data: text, or a reference's character.
    Text(Cow<'d, str>),
    /// A CDATA section's text: character data, but a node of its own, an empty one too.
    CData(Cow<'d, str>),
    /// A comment's text.
    Comment(Cow<'d, str>),
    /// A processing instruction's text, past its target.
    Pi(Cow<'d, str>),
}

/// Where a document's read stands: before its root element, inside it, or past its end.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Place {
    Prolog,
    Root,
    Epilog,
}

/// An element open: where its name starts in [`Tree::names`], and the bindings in scope at its start.
struct Open {
    name: usize,
    bindings: usize,
}

/// What a document's read knows of the elements open, apart from quick-xml's reader and its buffer.
struct Tree {
    place: Place,
    /// The open elements' names, end to end, each where its [`Open`] says.
    names: String,
    open: Vec<Open>,
    bindings: Vec<Binding>,
    attributes: Vec<Attr>,
    /// An empty element read: its end is the next node.
    closing: bool,
    /// Whether a node other than whitespace has been read: a document of none is empty.
    held: bool,
    /// The document's first namespace fault, raised where the parse ends.
    noted: Option<String>,
}

/// A document read from a [`Source`], a [`Node`] at a time, each held to what libxml2 refuses.
pub struct Document {
    reader: Reader<Source>,
    buf: Vec<u8>,
    tree: Tree,
    /// Whether the next node read is the document's first.
    first: bool,
}

impl Document {
    pub fn new(source: Source) -> Self {
        let mut reader = Reader::from_reader(source);
        reader.config_mut().check_comments = true;
        let tree = Tree {
            place: Place::Prolog,
            names: String::new(),
            open: Vec::new(),
            bindings: vec![Binding { prefix: "xml".into(), uri: XML.into() }],
            attributes: Vec::new(),
            closing: false,
            held: false,
            noted: None,
        };
        Self { reader, buf: Vec::new(), tree, first: true }
    }

    pub fn source(&mut self) -> &mut Source {
        self.reader.get_mut()
    }

    /// Read the document's next node and hand it to *visit*: its result, or `None` at the document's end (where its
    /// first namespace fault is raised); or why the read stops.
    pub fn next<T>(&mut self, visit: impl FnOnce(Node<'_>) -> T) -> Result<Option<T>, Stop> {
        if self.tree.closing {
            self.tree.closing = false;
            self.tree.close();
            return Ok(Some(visit(Node::End)));
        }
        loop {
            self.reader.get_mut().begin();
            let first = std::mem::replace(&mut self.first, false);
            self.buf.clear();
            let event = match self.reader.read_event_into(&mut self.buf) {
                Ok(event) => event,
                Err(e) => return Err(self.quick(&e)),
            };
            let source = self.reader.get_ref();
            let flagged = source.flagged;
            let tree = &mut self.tree;
            tree.held |= !matches!(event, Event::Text(_) | Event::Eof);
            let place = tree.place;
            let (kind, words) = match event {
                Event::Start(_) | Event::Empty(_) if place == Place::Epilog => {
                    (Kind::Other, "an element after the root element ends".to_string())
                }
                Event::Start(tag) => {
                    return tree.start(&tag, tag.name().0.len(), false, source).map(|e| Some(visit(e)));
                }
                Event::Empty(tag) => return tree.start(&tag, tag.name().0.len(), true, source).map(|e| Some(visit(e))),
                Event::End(_) => {
                    tree.close();
                    return Ok(Some(visit(Node::End)));
                }
                Event::Text(text) => match checked_text(&text, place, flagged) {
                    Ok(()) => return Ok(Some(visit(Node::Text(line_ends(&text))))),
                    Err(words) => (Kind::Other, words),
                },
                Event::GeneralRef(reference) => match (place, character(&reference)) {
                    (Place::Root, Some(c)) => return Ok(Some(visit(Node::Text(Cow::Owned(c.to_string()))))),
                    (Place::Root, None) => (Kind::Other, format!("&{}; is no reference XML reads", &*reference)),
                    _ => (Kind::Other, "a reference outside the root element".to_string()),
                },
                Event::CData(data) => match (place, refused(&data, flagged)) {
                    (Place::Root, None) => return Ok(Some(visit(Node::CData(line_ends(&data))))),
                    (Place::Root, Some(c)) => (Kind::Other, refusal(c)),
                    _ => (Kind::Other, "a CDATA section outside the root element".to_string()),
                },
                Event::Comment(comment) => match refused(&comment, flagged) {
                    None => return Ok(Some(visit(Node::Comment(line_ends(&comment))))),
                    Some(c) => (Kind::Other, refusal(c)),
                },
                Event::PI(pi) => {
                    let target = pi.target();
                    if let Some(c) = refused(&pi, flagged) {
                        (Kind::Other, refusal(c))
                    } else if !is_name(target) {
                        (Kind::Other, format!("the processing instruction's target {target:?} is no XML name"))
                    } else if target.len() == 3 && target.eq_ignore_ascii_case("xml") {
                        (Kind::Other, "a processing instruction's target is xml, which XML reserves".to_string())
                    } else {
                        if target.contains(':') {
                            let at = source.marked();
                            tree.note(format!("the processing instruction's target {target:?} holds a colon, {at}"));
                        }
                        let text = pi.content().trim_start_matches(is_space);
                        return Ok(Some(visit(Node::Pi(line_ends(text)))));
                    }
                }
                Event::Decl(declaration) if first => match declared(&declaration[3..]) {
                    Ok(None) => continue,
                    Ok(Some(encoding)) => return Err(Stop::Encoding(encoding)),
                    Err(words) => (Kind::Other, words.to_string()),
                },
                Event::Decl(_) => (Kind::Other, "an XML declaration away from the document's start".to_string()),
                Event::DocType(_) => return Err(Stop::Doctype),
                Event::Eof => {
                    let source = self.reader.get_ref();
                    return tree.ended(source.position()).map(|()| None);
                }
            };
            return Err(tree.malformed(kind, format!("{words}, {}", source.marked())));
        }
    }

    /// The stop for quick-xml's error, met reading a node.
    fn quick(&mut self, error: &Error) -> Stop {
        let source = self.reader.get_mut();
        if let Some(stop) = source.stop.take() {
            return stop; // the stream's own, or the fence's: no fault of the document's
        }
        let (at, end, ended) = (source.marked(), source.position(), source.ended);
        let (kind, words) = match error {
            // A character the stream ends inside was cut, as any markup it ends inside.
            Error::Encoding(EncodingError::Utf8(e)) if ended && e.error_len().is_none() => {
                (Kind::Cut, format!("it ends inside a character, {end}"))
            }
            Error::Encoding(_) => (Kind::Undecoded, format!("bytes that are not UTF-8, {at}")),
            Error::Syntax(syntax) if ended => (Kind::Cut, format!("it ends inside {}, {end}", unclosed(*syntax))),
            Error::IllFormed(IllFormedError::UnclosedReference) if ended => {
                (Kind::Cut, format!("it ends inside a reference, {end}"))
            }
            Error::IllFormed(IllFormedError::MismatchedEndTag { expected, found }) => {
                (Kind::Other, format!("the end tag </{found}> closes <{expected}>, {at}"))
            }
            Error::IllFormed(IllFormedError::UnmatchedEndTag(name)) => {
                (Kind::Other, format!("the end tag </{name}> closes no element, {at}"))
            }
            Error::IllFormed(IllFormedError::DoubleHyphenInComment) => {
                (Kind::Other, format!("a comment holds --, {at}"))
            }
            Error::IllFormed(IllFormedError::UnclosedReference) => {
                (Kind::Other, format!("an & opens no reference, {at}"))
            }
            Error::Syntax(SyntaxError::InvalidBangMarkup) => {
                (Kind::Other, format!("markup opening <! is no comment, CDATA section or document type, {at}"))
            }
            other => (Kind::Other, format!("{other}, {at}")),
        };
        self.tree.malformed(kind, words)
    }
}

impl Tree {
    /// The stop for a fault that ends the parse: the document's first fault, this one or a namespace fault before it.
    fn malformed(&mut self, kind: Kind, words: String) -> Stop {
        match self.noted.take() {
            Some(noted) => Stop::Malformed(Kind::Other, noted),
            None => Stop::Malformed(kind, words),
        }
    }

    /// Note a namespace fault, the parse going on: the document's first is raised where the parse ends.
    fn note(&mut self, words: String) {
        self.noted.get_or_insert(words);
    }

    /// Read an element's start tag, *text* its name (its first `name_len` bytes) then its attributes: each checked,
    /// its namespace declarations bound, its names resolved; or the fault that ends the parse.
    fn start<'t>(&'t mut self, text: &'t str, name_len: usize, empty: bool, source: &Source) -> Result<Node<'t>, Stop> {
        let name = &text[..name_len];
        let parsed = if self.open.len() == DEPTH {
            Err(format!("elements nest over {DEPTH} deep"))
        } else if let Some(c) = refused(text, source.flagged) {
            Err(refusal(c))
        } else if !is_name(name) {
            Err(format!("the element name {name:?} is no XML name"))
        } else {
            attributes(text, name_len, &mut self.attributes).map_err(|words| format!("{words} in <{name}>"))
        };
        let (declarations, colons) = match parsed {
            Ok(found) => found,
            Err(words) => return Err(self.malformed(Kind::Other, format!("{words}, {}", source.marked()))),
        };
        // Where a namespace fault is noted: found only for one.
        let at = Marked(source);
        let scope = self.bindings.len();
        for attr in self.attributes.iter().filter(|_| declarations) {
            if !attr.declaration {
                continue;
            }
            let uri = normalized(&text[attr.value.clone()]);
            match bound(&text[attr.name.clone()], &uri) {
                Ok(Some(prefix)) => self.bindings.push(Binding { prefix: prefix.into(), uri }),
                Ok(None) => {}
                Err(words) => {
                    self.noted.get_or_insert(format!("{words}, {at}"));
                }
            }
        }
        let (prefix, local, qualified) = split(name);
        if !qualified {
            self.note(format!("the element name {name:?} is no qualified name, {at}"));
        }
        let binding = match prefix {
            Some(prefix) => {
                let found = lookup(&self.bindings, prefix);
                if found.is_none() {
                    self.note(format!("the prefix {prefix} of <{name}> is bound to no namespace, {at}"));
                }
                found
            }
            None => lookup(&self.bindings, "").filter(|&found| !self.bindings[found].uri.is_empty()),
        };
        for at_attr in (0..self.attributes.len()).filter(|_| colons) {
            let attr = &self.attributes[at_attr];
            if attr.declaration {
                continue;
            }
            let attr_name = &text[attr.name.clone()];
            let (attr_prefix, _, attr_qualified) = split(attr_name);
            if !attr_qualified {
                self.note(format!("the attribute name {attr_name:?} is no qualified name, {at}"));
            }
            if let Some(attr_prefix) = attr_prefix {
                let found = lookup(&self.bindings, attr_prefix);
                if found.is_none() {
                    self.note(format!(
                        "the prefix {attr_prefix} of the attribute {attr_name} is bound to no namespace, {at}"
                    ));
                }
                let attr = &mut self.attributes[at_attr];
                attr.prefix = Some(attr_prefix.len());
                attr.binding = found;
            }
        }
        if colons && let Some(twice) = twice_in_one_namespace(text, &self.attributes, &self.bindings) {
            self.note(format!("the attribute {twice} is written twice in one namespace in <{name}>, {at}"));
        }
        self.place = Place::Root;
        self.open.push(Open { name: self.names.len(), bindings: scope });
        self.names.push_str(name);
        self.closing = empty;
        let ns = binding.map(|found| self.bindings[found].uri.as_str());
        let name = match prefix {
            Some(prefix) => Name { ns, prefix: Some(prefix), local },
            None => Name { ns, prefix: None, local: name },
        };
        Ok(Node::Start(Element { name, text, attributes: &self.attributes, bindings: &self.bindings }))
    }

    /// Close the innermost element: its bindings out of scope, and the root's close the document's content.
    fn close(&mut self) {
        let open = self.open.pop().expect("quick-xml closes only an open element");
        self.names.truncate(open.name);
        self.bindings.truncate(open.bindings);
        if self.open.is_empty() {
            self.place = Place::Epilog;
        }
    }

    /// The document's end, at *end*: refused where it is empty, ends inside its root or before it, or holds a
    /// namespace fault.
    fn ended(&mut self, end: Position) -> Result<(), Stop> {
        match self.place {
            Place::Prolog if !self.held => Err(Stop::Empty),
            Place::Prolog => Err(self.malformed(Kind::Cut, format!("it ends before its root element, {end}"))),
            Place::Root => {
                let inner = &self.names[self.open.last().expect("an element is open").name..];
                let words = format!("it ends inside <{inner}>, {end}");
                Err(self.malformed(Kind::Cut, words))
            }
            Place::Epilog => self.noted.take().map_or(Ok(()), |noted| Err(Stop::Malformed(Kind::Other, noted))),
        }
    }
}

/// What a document ends inside, cut before *syntax*'s markup closed.
fn unclosed(syntax: SyntaxError) -> &'static str {
    match syntax {
        SyntaxError::InvalidBangMarkup => "markup opening <!",
        SyntaxError::UnclosedPI => "a processing instruction",
        SyntaxError::UnclosedXmlDecl => "its XML declaration",
        SyntaxError::UnclosedComment => "a comment",
        SyntaxError::UnclosedDoctype => "a document type declaration",
        SyntaxError::UnclosedCData => "a CDATA section",
        SyntaxError::UnclosedTag => "a tag",
        SyntaxError::UnclosedSingleQuotedAttributeValue | SyntaxError::UnclosedDoubleQuotedAttributeValue => {
            "an attribute's value"
        }
    }
}

/// XML's whitespace: space, tab, LF and CR.
fn is_space(c: char) -> bool {
    matches!(c, ' ' | '\t' | '\n' | '\r')
}

/// Whether XML 1.0 allows *c* in a document.
fn is_char(c: char) -> bool {
    matches!(c, '\t' | '\n' | '\r' | ' '..='\u{D7FF}' | '\u{E000}'..='\u{FFFD}' | '\u{10000}'..)
}

/// Whether *bytes* hold one XML may refuse: a C0 control but tab, LF and CR, or the first of U+FFFE's and U+FFFF's.
fn flagged(bytes: &[u8]) -> bool {
    // A pass with no branch, which the compiler vectorizes over a chunk.
    let flagged = bytes.iter().fold(0, |flagged, &b| {
        let control = u8::from(b < 0x20) & u8::from(b != b'\t') & u8::from(b != b'\n') & u8::from(b != b'\r');
        flagged | control | u8::from(b == 0xEF)
    });
    flagged != 0
}

/// The first character in *text* XML refuses (a C0 control but tab, LF and CR; U+FFFE; U+FFFF), if any, where a
/// chunk it stands in is *flagged*.
fn refused(text: &str, flagged: bool) -> Option<char> {
    if flagged { text.chars().find(|&c| !is_char(c)) } else { None }
}

fn refusal(c: char) -> String {
    format!("the character U+{:04X}, which XML refuses", u32::from(c))
}

/// Text checked: no character XML refuses or `]]>` in it, and only whitespace outside the root element.
fn checked_text(text: &str, place: Place, flagged: bool) -> Result<(), String> {
    if let Some(c) = refused(text, flagged) {
        return Err(refusal(c));
    }
    match place {
        Place::Root if text.contains("]]>") => Err("text holds ]]>, which only closes a CDATA section".into()),
        Place::Root => Ok(()),
        Place::Prolog | Place::Epilog if text.chars().all(is_space) => Ok(()),
        Place::Prolog => Err("text before the root element".into()),
        Place::Epilog => Err("text after the root element ends".into()),
    }
}

/// *text* with each CRLF and lone CR as LF, as XML reads its line ends.
fn line_ends(text: &str) -> Cow<'_, str> {
    if text.contains('\r') { Cow::Owned(text.replace("\r\n", "\n").replace('\r', "\n")) } else { Cow::Borrowed(text) }
}

/// The character the reference `&name;` stands for: one of XML's five entities, or a character XML allows.
fn character(name: &str) -> Option<char> {
    match name {
        "lt" => Some('<'),
        "gt" => Some('>'),
        "amp" => Some('&'),
        "apos" => Some('\''),
        "quot" => Some('"'),
        _ => {
            let number = name.strip_prefix('#')?;
            let (digits, radix) = number.strip_prefix('x').map_or((number, 10), |hex| (hex, 16));
            if digits.is_empty() || !digits.chars().all(|c| c.is_digit(radix)) {
                return None;
            }
            char::from_u32(u32::from_str_radix(digits, radix).ok()?).filter(|&c| is_char(c))
        }
    }
}

/// An attribute's *raw* value as XML reads it (its references checked): each reference its character, each tab,
/// LF, CR and CRLF a space.
fn normalized(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len());
    let mut rest = raw;
    while let Some(at) = rest.find(['&', '\t', '\n', '\r']) {
        out.push_str(&rest[..at]);
        let (piece, after) = match rest.as_bytes()[at] {
            b'&' => {
                let end = at + rest[at..].find(';').expect("a reference checked closes");
                (character(&rest[at + 1..end]).expect("a reference checked reads"), end + 1)
            }
            b'\r' if rest.as_bytes().get(at + 1) == Some(&b'\n') => (' ', at + 2),
            _ => (' ', at + 1),
        };
        out.push(piece);
        rest = &rest[after..];
    }
    out.push_str(rest);
    out
}

/// Whether *c* may start an XML name (XML 1.0, fifth edition, as libxml2 reads it).
fn is_name_start(c: char) -> bool {
    matches!(c,
        ':' | 'A'..='Z' | '_' | 'a'..='z' | '\u{C0}'..='\u{D6}' | '\u{D8}'..='\u{F6}' | '\u{F8}'..='\u{2FF}'
        | '\u{370}'..='\u{37D}' | '\u{37F}'..='\u{1FFF}' | '\u{200C}'..='\u{200D}' | '\u{2070}'..='\u{218F}'
        | '\u{2C00}'..='\u{2FEF}' | '\u{3001}'..='\u{D7FF}' | '\u{F900}'..='\u{FDCF}' | '\u{FDF0}'..='\u{FFFD}'
        | '\u{10000}'..='\u{EFFFF}')
}

/// Whether *c* may stand in an XML name past its first character.
fn is_name_char(c: char) -> bool {
    is_name_start(c) || matches!(c, '-' | '.' | '0'..='9' | '\u{B7}' | '\u{300}'..='\u{36F}' | '\u{203F}'..='\u{2040}')
}

/// Each ASCII byte's place in an XML name: 2 where it may start one, 1 where it may only follow, 0 where neither.
const NAME_BYTES: [u8; 128] = {
    let mut table = [0; 128];
    let mut b = 0;
    while b < table.len() {
        table[b] = match b as u8 {
            b':' | b'_' | b'A'..=b'Z' | b'a'..=b'z' => 2,
            b'-' | b'.' | b'0'..=b'9' => 1,
            _ => 0,
        };
        b += 1;
    }
    table
};

fn is_name(name: &str) -> bool {
    let bytes = name.as_bytes();
    if bytes.is_ascii() {
        let place = |b: &u8| NAME_BYTES[usize::from(*b)];
        return bytes.first().is_some_and(|b| place(b) == 2) && bytes[1..].iter().all(|b| place(b) != 0);
    }
    let mut chars = name.chars();
    chars.next().is_some_and(is_name_start) && chars.all(is_name_char)
}

/// *name*'s prefix and local name, and whether it is a qualified name (a prefix, a colon and a local name, neither
/// holding a colon); one that is not is split as libxml2 recovers it: `a:b:c` is `b:c` of `a`, and `:a` and `a:` have
/// no prefix.
fn split(name: &str) -> (Option<&str>, &str, bool) {
    match name.split_once(':') {
        None => (None, name, true),
        Some((prefix, local))
            if !prefix.is_empty() && local.chars().next().is_some_and(|c| c != ':' && is_name_start(c)) =>
        {
            (Some(prefix), local, !local.contains(':'))
        }
        Some(_) => (None, name, false),
    }
}

/// The binding of *prefix* in scope (`""` the default namespace's), the innermost.
fn lookup(bindings: &[Binding], prefix: &str) -> Option<usize> {
    bindings.iter().rposition(|binding| binding.prefix == prefix)
}

/// The prefix the namespace declaration *declared* (`xmlns`, `xmlns:p`) binds to *uri*: `None` for one that binds
/// none (`xml`'s own namespace to `xml`); or why XML refuses the binding, which is dropped.
fn bound<'n>(declared: &'n str, uri: &str) -> Result<Option<&'n str>, String> {
    let prefix = declared.strip_prefix("xmlns:").unwrap_or("");
    match prefix {
        "" if declared != "xmlns" => Err(format!("the namespace declaration {declared} names no prefix")),
        _ if prefix.contains(':') => Err(format!("the namespace declaration {declared} is no qualified name")),
        "xml" if uri == XML => Ok(None),
        "xml" => Err(format!("xmlns:xml binds the prefix xml to {uri:?}, not to {XML:?}")),
        "xmlns" => Err("xmlns:xmlns binds the prefix xmlns, which XML reserves".to_string()),
        _ if uri == XML => Err(format!("{declared} binds the namespace of the prefix xml, which XML reserves")),
        _ if uri == XMLNS => Err(format!("{declared} binds the namespace of xmlns, which XML reserves")),
        "" => Ok(Some("")),
        _ if uri.is_empty() => Err(format!("{declared} binds the prefix {prefix} to no namespace")),
        _ => Ok(Some(prefix)),
    }
}

/// An attribute's local name that another of *attributes* has in its namespace, under another prefix.
fn twice_in_one_namespace<'t>(text: &'t str, attributes: &[Attr], bindings: &[Binding]) -> Option<&'t str> {
    let named = attributes.iter().filter_map(|attr| {
        let uri = bindings[attr.binding?].uri.as_str();
        Some((uri, &text[attr.name.start + attr.prefix? + 1..attr.name.end]))
    });
    twice(named).map(|(_, local)| local)
}

/// Parse the attributes of the start tag *text*, past its name's `name_len` bytes, into *attributes*: each apart,
/// written once, its value quoted and holding no `<` and only references XML reads; or what is wrong. Returns whether
/// one is a namespace declaration, and whether one is named with a colon.
fn attributes(text: &str, name_len: usize, attributes: &mut Vec<Attr>) -> Result<(bool, bool), String> {
    attributes.clear();
    let (mut declarations, mut colons) = (false, false);
    let bytes = text.as_bytes();
    let mut at = name_len;
    loop {
        let apart = at;
        while bytes.get(at).is_some_and(|&b| is_space(char::from(b))) {
            at += 1;
        }
        if at == bytes.len() {
            break;
        }
        if at == apart {
            return Err("attributes not apart".into());
        }
        let start = at;
        // One pass finds the name's end and whether each byte is an ASCII name's (as most are): `is_name` reads others.
        let mut plain = true;
        while let Some(&b) = bytes.get(at).filter(|&&b| b != b'=' && !is_space(char::from(b))) {
            plain &= b < 0x80 && NAME_BYTES[usize::from(b)] != 0;
            at += 1;
        }
        let name_end = at;
        let name = &text[start..name_end];
        let named =
            if plain { bytes.get(start).is_some_and(|&b| NAME_BYTES[usize::from(b)] == 2) } else { is_name(name) };
        if !named {
            return Err(format!("the attribute name {name:?} is no XML name"));
        }
        while bytes.get(at).is_some_and(|&b| is_space(char::from(b))) {
            at += 1;
        }
        if bytes.get(at) != Some(&b'=') {
            return Err(format!("the attribute {name} has no value"));
        }
        at += 1;
        while bytes.get(at).is_some_and(|&b| is_space(char::from(b))) {
            at += 1;
        }
        let Some(&quote @ (b'"' | b'\'')) = bytes.get(at) else {
            return Err(format!("the value of the attribute {name} is not quoted"));
        };
        let open = at + 1;
        let close =
            open + memchr::memchr(quote, &bytes[open..]).ok_or_else(|| format!("the value of {name} is not closed"))?;
        let value = &text[open..close];
        if value.contains('<') {
            return Err(format!("the value of the attribute {name} holds <"));
        }
        let escaped = value.bytes().any(|b| matches!(b, b'&' | b'\t' | b'\n' | b'\r'));
        for (piece_at, _) in value.match_indices('&').filter(|_| escaped) {
            let reference = value[piece_at + 1..].split_once(';').map(|(name, _)| name);
            if reference.and_then(character).is_none() {
                return Err(format!("the value of the attribute {name} holds an & that is no reference XML reads"));
            }
        }
        let declaration = name == "xmlns" || name.starts_with("xmlns:");
        declarations |= declaration;
        colons |= !declaration && memchr::memchr(b':', name.as_bytes()).is_some();
        attributes.push(Attr {
            name: start..name_end,
            prefix: None,
            value: open..close,
            escaped,
            binding: None,
            declaration,
        });
        at = close + 1;
    }
    let name_of = |attr: &Attr| &text[attr.name.clone()];
    let twice = if attributes.len() <= 8 {
        (1..attributes.len()).find_map(|at| {
            let name = name_of(&attributes[at]);
            attributes[..at].iter().any(|other| name_of(other) == name).then_some(name)
        })
    } else {
        twice(attributes.iter().map(name_of))
    };
    match twice {
        Some(name) => Err(format!("the attribute {name} is written twice")),
        None => Ok((declarations, colons)),
    }
}

/// An item *items* holds twice, if any: compared pair by pair for a few, sorted for more (a hostile tag's thousands).
fn twice<T: Ord + Copy>(items: impl Iterator<Item = T>) -> Option<T> {
    let mut items: Vec<T> = items.collect();
    if items.len() <= 8 {
        return items.iter().enumerate().find_map(|(at, item)| items[..at].contains(item).then_some(*item));
    }
    items.sort_unstable();
    items.windows(2).find_map(|pair| (pair[0] == pair[1]).then_some(pair[0]))
}

/// Read the pseudo-attribute *name* at the front of *rest*, past the whitespace before it: its value, or `None` where
/// *rest* opens with no whitespace and *name*.
fn pseudo<'t>(rest: &mut &'t str, name: &str) -> Result<Option<&'t str>, &'static str> {
    let after = rest.trim_start_matches(is_space);
    if after.len() == rest.len() || !after.starts_with(name) {
        return Ok(None);
    }
    let after = after[name.len()..].trim_start_matches(is_space);
    let after = after.strip_prefix('=').ok_or("its XML declaration lacks an =")?.trim_start_matches(is_space);
    let quote =
        after.chars().next().filter(|&c| c == '"' || c == '\'').ok_or("its XML declaration's value is not quoted")?;
    let (value, after) = after[1..].split_once(quote).ok_or("its XML declaration's value is not closed")?;
    *rest = after;
    Ok(Some(value))
}

/// Check an XML declaration's text past `xml` as libxml2 reads one: its version (a digit, `.` and digits, of XML 1),
/// then its encoding (a name) and whether it stands alone (`yes` or `no`), each apart and quoted. Returns the encoding
/// it declares where that is no UTF-8 (the one a document is read in), or what is wrong.
fn declared(text: &str) -> Result<Option<String>, &'static str> {
    let mut rest = text;
    let version = pseudo(&mut rest, "version")?.ok_or("its XML declaration states no version")?;
    let mut digits = version.chars();
    let numbered = digits.next().is_some_and(|c| c.is_ascii_digit()) && digits.next() == Some('.');
    if !(numbered && digits.all(|c| c.is_ascii_digit())) {
        return Err("its XML declaration's version is no version number");
    }
    if !version.starts_with("1.") {
        return Err("its XML declaration states a version of XML other than 1");
    }
    let encoding = pseudo(&mut rest, "encoding")?;
    if let Some(encoding) = encoding {
        let mut chars = encoding.chars();
        let named = chars.next().is_some_and(|c| c.is_ascii_alphabetic());
        if !(named && chars.all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'))) {
            return Err("its XML declaration's encoding is no encoding name");
        }
    }
    if pseudo(&mut rest, "standalone")?.is_some_and(|standalone| standalone != "yes" && standalone != "no") {
        return Err("its XML declaration's standalone is neither yes nor no");
    }
    if !rest.trim_start_matches(is_space).is_empty() {
        return Err("its XML declaration holds more than a version, an encoding and standalone");
    }
    let utf8 = |name: &str| name.eq_ignore_ascii_case("utf-8") || name.eq_ignore_ascii_case("utf8");
    Ok(encoding.filter(|&name| !utf8(name)).map(str::to_string))
}
