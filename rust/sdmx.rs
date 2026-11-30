//! An SDMX-ML 1.0 compact data message's data set read as it streams in: a row an observation (its series' key, then
//! its attributes) or a series (its attributes and its annotations' texts), as `flatread._stages.Sdmx` read it through
//! lxml's `iterparse` before the native core, check for check. `tests/test_native.py` holds it to that reading, kept as
//! `tests/support/iterparse.py`.
//!
//! The message is XML as [`crate::xml`] reads it, a node at a time. Each check is made where lxml's was, so a message
//! holding several faults is refused for the one lxml met first: a data set's place when it starts; a series' place,
//! its content and its attributes when it ends, then what stands before it in its data set; what stands in a data set
//! after its last series when the data set ends; what follows the last data set, and whether the one read and a
//! series in it were found, where the message ends. The bytes of the message outside any series (its head, what stands
//! between two series) run at most `loose` bytes at a stretch: the read stops at the byte past it.

use std::collections::HashMap;
use std::sync::Arc;

use arrow_array::builder::StringViewBuilder;
use arrow_array::{ArrayRef, RecordBatch};
use arrow_schema::{DataType, Field, Schema};
use pyo3::create_exception;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use crate::stream::Stream;
use crate::xml::{Document, Element, Kind, Name, Node, Source, Stop};

create_exception!(
    _native,
    SdmxError,
    PyValueError,
    "An SDMX message `read_sdmx` refuses: args are why (`root`, `placed`, `cut`, ...) and what it found, for `Sdmx` to \
     word."
);

/// What a message is read for: `Sdmx`'s settings, its element names resolved.
#[derive(FromPyObject)]
#[pyo3(from_item_all)]
pub struct Spec {
    /// The namespace and local name of the message's root, a data set, an observation, a series' annotations, and an
    /// annotation, its type and its text.
    root: (String, String),
    data_set: (String, String),
    observation: (String, String),
    annotations: (String, String),
    annotation: (String, String),
    annotation_type: (String, String),
    annotation_text: (String, String),
    /// A series' local name, in any namespace.
    series: String,
    /// The data set's attribute naming it, and the name of the one read.
    id_attribute: String,
    read: String,
    /// Each column of the grid, in the struct's order: its label, its attribute's name or its annotation's type, and
    /// whether it is an annotation's. The first is the series' key, an attribute.
    columns: Vec<(String, String, bool)>,
    /// A row a series, else a row an observation.
    by_series: bool,
    /// The most bytes at a stretch outside any series.
    loose: u64,
}

fn names(pair: &(String, String)) -> (&str, &str) {
    (&pair.0, &pair.1)
}

/// Why a message is refused, for `Sdmx` to word.
enum Fault {
    Stop(Stop),
    /// The root's tag.
    Root(String),
    /// A data set elsewhere than after the last, in the root.
    Placed,
    /// A data set's name: it holds other than series.
    Only(String),
    /// A series' tag: it stands outside any data set.
    Outside(String),
    /// A series of the data set read holding other than its annotations and observations.
    Content,
    /// A data set's name, and the tag of an element standing where a series should.
    Stray(String, String),
    /// A data set's name, and text (its first 200 characters) standing where a series should.
    StrayText(String, String),
    /// A series of the data set read without its key.
    Key,
    /// The key of a series one of whose observations carries other than the struct's attributes.
    Observation(String),
    /// A series' key, and its attributes' names, sorted, which are not the struct's.
    Attributes(Option<String>, Vec<String>),
    /// A series' key: its annotations are not the struct's.
    Annotations(Option<String>),
    /// A series' key the data set read lists twice.
    Twice(String),
    /// Other than data sets after the last.
    After,
    /// The data sets' names, the one read not among them.
    NoSet(Vec<String>),
    /// The data set read holds no series.
    NoSeries,
}

impl Fault {
    fn raise(self) -> PyErr {
        match self {
            Fault::Stop(Stop::Python(e)) => e,
            Fault::Stop(Stop::Fence) => SdmxError::new_err(("loose",)),
            Fault::Stop(Stop::Empty) => SdmxError::new_err(("nothing",)),
            Fault::Stop(Stop::Malformed(kind, words)) => {
                let why = match kind {
                    Kind::Cut => "cut",
                    Kind::Undecoded => "undecoded",
                    Kind::Other => "malformed",
                };
                SdmxError::new_err((why, words))
            }
            Fault::Stop(Stop::Doctype) => SdmxError::new_err(("doctype",)),
            Fault::Stop(Stop::Encoding(encoding)) => SdmxError::new_err(("encoding", encoding)),
            Fault::Root(tag) => SdmxError::new_err(("root", tag)),
            Fault::Placed => SdmxError::new_err(("placed",)),
            Fault::Only(set) => SdmxError::new_err(("only", set)),
            Fault::Outside(tag) => SdmxError::new_err(("outside", tag)),
            Fault::Content => SdmxError::new_err(("content",)),
            Fault::Stray(set, tag) => SdmxError::new_err(("stray", set, tag)),
            Fault::StrayText(set, text) => SdmxError::new_err(("stray_text", set, text)),
            Fault::Key => SdmxError::new_err(("key",)),
            Fault::Observation(key) => SdmxError::new_err(("observation", key)),
            Fault::Attributes(key, names) => SdmxError::new_err(("attributes", key, names)),
            Fault::Annotations(key) => SdmxError::new_err(("annotations", key)),
            Fault::Twice(key) => SdmxError::new_err(("twice", key)),
            Fault::After => SdmxError::new_err(("after",)),
            Fault::NoSet(sets) => SdmxError::new_err(("none", sets)),
            Fault::NoSeries => SdmxError::new_err(("empty",)),
        }
    }
}

/// Blank as Python's `str.strip()` reads it, which strips what Rust's `char::is_whitespace` does of the characters
/// XML allows (Python adds U+001C to U+001F, which XML refuses).
fn blank(text: &str) -> bool {
    text.chars().all(char::is_whitespace)
}

/// Blank as `normalize-space()` reads it: XML's whitespace alone.
fn spaces(text: &str) -> bool {
    text.bytes().all(|b| matches!(b, b' ' | b'\t' | b'\n' | b'\r'))
}

/// The first 200 characters of *text*, as Python's `text[:200]`.
fn shown(text: &str) -> String {
    text.chars().take(200).collect()
}

/// The element open, as the read knows it.
enum Role {
    Root,
    /// A data set, the root's child.
    Set,
    /// A series: in the data set read (its content checked), and outside any data set. *stray* is its tag where lxml
    /// names it no series (`p:Series`, of a prefix bound to no namespace; `_named` read lxml's tag) or it stands
    /// outside a data set.
    Series {
        read: bool,
        outside: bool,
        stray: Option<String>,
    },
    /// An observation of the series read.
    Observation,
    /// The annotations of the series read, read by series; an annotation in them; its type or its text.
    Annotations,
    Annotation,
    Part {
        kind: bool,
    },
    Other,
}

/// What stands last in a data set before a series: what `_drop_read` checked lxml's previous sibling for.
enum Child {
    Series,
    /// An element's tag: any but a series lxml names one.
    Element(String),
    /// A comment's or a processing instruction's text, its first 200 characters.
    Leaf(String),
}

/// The data set open.
struct Set {
    name: String,
    /// Its text before its first child, and its last child and the text since.
    first: String,
    last: Option<Child>,
    tail: String,
}

/// An annotation of the series read: whether it is one (an annotation element of a type and a text, nothing else, no
/// text beside them), its type's text and its text's.
struct Note {
    whole: bool,
    parts: u8,
    kind: String,
    text: String,
}

/// The series read.
struct Series {
    key: Option<String>,
    /// Its attributes, each its name as lxml writes it and its value (a row a series).
    attributes: Vec<(String, String)>,
    /// Its child nodes read, and whether one is other than its annotations (first) and its observations.
    nodes: usize,
    other: bool,
    /// Its observations, their attributes all told, and how many carry each column's (a row an observation).
    observations: usize,
    carried: usize,
    found: Vec<usize>,
    /// Its annotations (a row a series): their text before the first is blank, and each.
    annotated: Option<(bool, Vec<Note>)>,
}

/// A message's read: where it stands, and the grid's columns so far.
struct Read<'s> {
    spec: &'s Spec,
    /// The struct's attributes' names, sorted, and its annotations' types (a row a series).
    sorted: Vec<&'s str>,
    kinds: Vec<&'s str>,
    roles: Vec<Role>,
    /// The root's tag, and whether it is the message's root.
    root: Option<(String, bool)>,
    /// Whether the root's last child is a data set, and the text since it is blank; whether a data set has ended.
    last_set: bool,
    tail_blank: bool,
    ended: bool,
    sets: Vec<String>,
    set: Option<Set>,
    series: Option<Series>,
    /// The series of the data set read found, and each key's first (a row a series): the earliest held twice.
    found: usize,
    keys: HashMap<String, usize>,
    twice: Option<(usize, String)>,
    columns: Vec<StringViewBuilder>,
    /// Each name of an observation's attributes the columns read, and the columns reading it (a row an observation);
    /// and the name each place in an observation's attributes held last.
    observed: Vec<(&'s str, Vec<usize>)>,
    order: Vec<usize>,
    /// Whether a series started (`true`) or ended at the node read: the stretch outside series ends or starts.
    turned: Option<bool>,
}

impl<'s> Read<'s> {
    fn new(spec: &'s Spec) -> Self {
        let mut sorted: Vec<&str> =
            spec.columns.iter().filter(|(_, _, annotated)| !annotated).map(|(_, name, _)| name.as_str()).collect();
        sorted.sort_unstable();
        let kinds =
            spec.columns.iter().filter(|(_, _, annotated)| *annotated).map(|(_, kind, _)| kind.as_str()).collect();
        let mut observed: Vec<(&str, Vec<usize>)> = Vec::new();
        for (column, (_, name, _)) in spec.columns.iter().enumerate().skip(1) {
            match observed.iter_mut().find(|(seen, _)| seen == name) {
                Some((_, columns)) => columns.push(column),
                None => observed.push((name, vec![column])),
            }
        }
        Self {
            spec,
            sorted,
            kinds,
            roles: Vec::new(),
            root: None,
            last_set: false,
            tail_blank: true,
            ended: false,
            sets: Vec::new(),
            set: None,
            series: None,
            found: 0,
            keys: HashMap::new(),
            twice: None,
            columns: spec.columns.iter().map(|_| StringViewBuilder::new()).collect(),
            observed,
            order: Vec::new(),
            turned: None,
        }
    }

    fn visit(&mut self, node: Node<'_>) -> Result<(), Fault> {
        match node {
            Node::Start(element) => self.start(&element),
            Node::End => self.end(),
            Node::Text(text) => {
                self.text(&text, false);
                Ok(())
            }
            Node::CData(text) => {
                self.text(&text, true);
                Ok(())
            }
            Node::Comment(text) | Node::Pi(text) => {
                self.leaf(&text);
                Ok(())
            }
        }
    }

    fn series(&mut self) -> &mut Series {
        self.series.as_mut().expect("inside the series read")
    }

    fn note(&mut self) -> &mut Note {
        let (_, notes) = self.series().annotated.as_mut().expect("inside the annotations read");
        notes.last_mut().expect("inside an annotation")
    }

    fn start(&mut self, element: &Element<'_>) -> Result<(), Fault> {
        let spec = self.spec;
        let name = element.name;
        let depth = self.roles.len();
        let is_set = name.is(names(&spec.data_set));
        let is_series = !is_set && name.local == spec.series;
        if depth == 0 {
            self.root = Some((name.tag(), name.is(names(&spec.root))));
        }
        if let Some((tag, false)) = &self.root
            && (is_set || is_series)
            && self.sets.is_empty()
        {
            return Err(Fault::Root(tag.clone()));
        }
        if depth == 1 {
            if is_set && !self.sets.is_empty() && !(self.last_set && self.tail_blank) {
                return Err(Fault::Placed);
            }
            self.last_set = is_set;
            self.tail_blank = true;
        }
        let role = if is_set {
            if depth != 1 {
                return Err(Fault::Placed);
            }
            let id = attribute(element, &spec.id_attribute).unwrap_or_default();
            self.sets.push(id.clone());
            self.set = Some(Set { name: id, first: String::new(), last: None, tail: String::new() });
            Role::Set
        } else if is_series {
            self.turned = Some(true);
            let in_set = matches!(self.roles.last(), Some(Role::Set));
            let read = in_set && self.sets.last() == Some(&spec.read);
            if read {
                self.series = Some(self.read_series(element));
            }
            let named = name.ns.is_some() || name.prefix.is_none();
            Role::Series { read, outside: !in_set, stray: (!named || !in_set).then(|| name.tag()) }
        } else if depth == 0 {
            Role::Root
        } else {
            self.child(element, &name)
        };
        if let Some(Role::Set) = self.roles.last()
            && !is_series
        {
            let set = self.set.as_mut().expect("inside a data set");
            set.last = Some(Child::Element(name.tag()));
            set.tail.clear();
        }
        self.roles.push(role);
        Ok(())
    }

    /// The role of an element neither a data set nor a series, by what it stands in.
    fn child(&mut self, element: &Element<'_>, name: &Name<'_>) -> Role {
        let spec = self.spec;
        match self.roles.last() {
            Some(Role::Series { read: true, .. }) => {
                let series = self.series();
                let first = series.nodes == 0;
                series.nodes += 1;
                if first && name.is(names(&spec.annotations)) {
                    if !spec.by_series {
                        return Role::Other; // its content is no observation's: read by series alone
                    }
                    series.annotated = Some((true, Vec::new()));
                    Role::Annotations
                } else if name.is(names(&spec.observation)) {
                    series.observations += 1;
                    if !spec.by_series {
                        self.observe(element);
                    }
                    Role::Observation
                } else {
                    series.other = true;
                    Role::Other
                }
            }
            Some(Role::Observation) => {
                self.series().other = true;
                Role::Other
            }
            Some(Role::Annotations) => {
                let whole = name.is(names(&spec.annotation));
                let (_, notes) = self.series().annotated.as_mut().expect("inside the annotations read");
                notes.push(Note { whole, parts: 0, kind: String::new(), text: String::new() });
                if whole { Role::Annotation } else { Role::Other }
            }
            Some(Role::Annotation) => {
                let note = self.note();
                note.parts += 1;
                if note.parts == 1 && name.is(names(&spec.annotation_type)) {
                    Role::Part { kind: true }
                } else if note.parts == 2 && name.is(names(&spec.annotation_text)) {
                    Role::Part { kind: false }
                } else {
                    note.whole = false;
                    Role::Other
                }
            }
            Some(Role::Part { .. }) => {
                self.note().whole = false;
                Role::Other
            }
            _ => Role::Other,
        }
    }

    /// The series read starting: its key, and its attributes where a row is a series.
    fn read_series(&self, element: &Element<'_>) -> Series {
        let spec = self.spec;
        let key = attribute(element, &spec.columns[0].1);
        let attributes = if spec.by_series {
            element.attributes().map(|attr| (attr.name.tag(), attr.value().into_owned())).collect()
        } else {
            Vec::new()
        };
        Series {
            key,
            attributes,
            nodes: 0,
            other: false,
            observations: 0,
            carried: 0,
            found: vec![0; spec.columns.len() - 1],
            annotated: None,
        }
    }

    /// An observation of the series read, a row an observation: each column's attribute (`@NAME`, written with no
    /// prefix) its cell.
    fn observe(&mut self, element: &Element<'_>) {
        let series = self.series.as_mut().expect("inside the series read");
        for (place, attr) in element.attributes().enumerate() {
            series.carried += 1;
            if attr.name.prefix.is_some() {
                continue;
            }
            let local = attr.name.local;
            // A message writes its observations' attributes in one order: the name in this place last is tried first.
            let guess = self.order.get(place).copied().filter(|&at| self.observed[at].0 == local);
            let Some(at) = guess.or_else(|| self.observed.iter().position(|(name, _)| *name == local)) else {
                continue;
            };
            if place >= self.order.len() {
                self.order.resize(place + 1, at);
            }
            self.order[place] = at;
            let value = attr.value();
            for &column in &self.observed[at].1 {
                self.columns[column].append_value(&value);
                series.found[column - 1] += 1;
            }
        }
    }

    fn end(&mut self) -> Result<(), Fault> {
        match self.roles.pop().expect("an element closes that opened") {
            Role::Set => {
                // `_only_series`: the data set's text before its first child, and its last series and what follows.
                let set = self.set.take().expect("inside a data set");
                let only_series = match set.last {
                    None => true,
                    Some(Child::Series) => blank(&set.tail),
                    Some(_) => false,
                };
                if !blank(&set.first) || !only_series {
                    return Err(Fault::Only(set.name));
                }
                self.ended = true;
            }
            Role::Series { read, outside, stray } => {
                self.turned = Some(false);
                if outside {
                    return Err(Fault::Outside(stray.expect("a series outside a data set has its tag")));
                }
                if read {
                    let series = self.series.take().expect("inside the series read");
                    self.found += 1;
                    self.row(series)?;
                }
                // `_drop_read`: what stands before the series in its data set, a series alone, apart.
                let set = self.set.as_mut().expect("a series in a data set");
                let refused = match &set.last {
                    None if !blank(&set.first) => Some(Fault::StrayText(set.name.clone(), shown(&set.first))),
                    Some(Child::Series) if !blank(&set.tail) => {
                        Some(Fault::StrayText(set.name.clone(), shown(set.tail.trim())))
                    }
                    None | Some(Child::Series) => None,
                    Some(Child::Element(tag)) => Some(Fault::Stray(set.name.clone(), tag.clone())),
                    Some(Child::Leaf(text)) => Some(Fault::StrayText(set.name.clone(), text.clone())),
                };
                if let Some(refused) = refused {
                    return Err(refused);
                }
                set.last = Some(stray.map_or(Child::Series, Child::Element));
                set.tail.clear();
            }
            Role::Annotation => {
                let note = self.note();
                if note.parts != 2 {
                    note.whole = false;
                }
            }
            _ => {}
        }
        Ok(())
    }

    /// The series read ended: checked, and its rows added.
    fn row(&mut self, series: Series) -> Result<(), Fault> {
        if series.other {
            return Err(Fault::Content);
        }
        if self.spec.by_series {
            let mut names: Vec<&str> = series.attributes.iter().map(|(name, _)| name.as_str()).collect();
            names.sort_unstable();
            if names != self.sorted {
                return Err(Fault::Attributes(series.key, names.into_iter().map(str::to_string).collect()));
            }
            let Some(texts) = annotated(series.annotated.as_ref(), &self.kinds) else {
                return Err(Fault::Annotations(series.key));
            };
            let mut texts = texts.into_iter();
            for ((_, name, annotated), column) in self.spec.columns.iter().zip(&mut self.columns) {
                if *annotated {
                    column.append_value(texts.next().expect("a text an annotation"));
                } else {
                    let (_, value) =
                        series.attributes.iter().find(|(tag, _)| tag == name).expect("its attributes checked");
                    column.append_value(value);
                }
            }
            let key = series.key.expect("its attributes checked");
            let at = self.found;
            match self.keys.get(&key) {
                Some(&first) => {
                    if self.twice.as_ref().is_none_or(|(earliest, _)| first < *earliest) {
                        self.twice = Some((first, key));
                    }
                }
                None => {
                    self.keys.insert(key, at);
                }
            }
            return Ok(());
        }
        let Some(key) = series.key else {
            return Err(Fault::Key);
        };
        let wanted = self.spec.columns.len() - 1;
        if series.carried != wanted * series.observations || series.found.iter().any(|&n| n != series.observations) {
            return Err(Fault::Observation(key));
        }
        for _ in 0..series.observations {
            self.columns[0].append_value(&key);
        }
        Ok(())
    }

    fn text(&mut self, text: &str, cdata: bool) {
        match self.roles.last() {
            Some(Role::Root) if !blank(text) => self.tail_blank = false,
            Some(Role::Set) => {
                let set = self.set.as_mut().expect("inside a data set");
                if set.last.is_none() { set.first.push_str(text) } else { set.tail.push_str(text) }
            }
            Some(Role::Series { read: true, .. }) if !spaces(text) => self.series().other = true,
            // Any text an observation holds is a node of it, an empty CDATA section's too.
            Some(Role::Observation) if cdata || !text.is_empty() => self.series().other = true,
            Some(Role::Annotations) => {
                let (before, notes) = self.series().annotated.as_mut().expect("inside the annotations read");
                match notes.last_mut() {
                    None => *before &= blank(text),
                    Some(note) => note.whole &= blank(text),
                }
            }
            Some(Role::Annotation) => {
                let note = self.note();
                note.whole &= blank(text);
            }
            Some(Role::Part { kind }) => {
                let kind = *kind;
                let note = self.note();
                if kind { note.kind.push_str(text) } else { note.text.push_str(text) }
            }
            _ => {}
        }
    }

    /// A comment or a processing instruction, *text* its text: a node of what it stands in.
    fn leaf(&mut self, text: &str) {
        match self.roles.last() {
            Some(Role::Root) => {
                self.last_set = false;
                self.tail_blank = true;
            }
            Some(Role::Set) => {
                let set = self.set.as_mut().expect("inside a data set");
                set.last = Some(Child::Leaf(shown(text)));
                set.tail.clear();
            }
            Some(Role::Series { read: true, .. }) => {
                let series = self.series();
                series.other = true;
                series.nodes += 1;
            }
            Some(Role::Observation) => self.series().other = true,
            Some(Role::Annotations) => {
                let (_, notes) = self.series().annotated.as_mut().expect("inside the annotations read");
                notes.push(Note { whole: false, parts: 0, kind: String::new(), text: String::new() });
            }
            Some(Role::Annotation | Role::Part { .. }) => self.note().whole = false,
            _ => {}
        }
    }

    /// The message ended: what follows the last data set, the data set read, a series in it and each key once.
    fn finish(self) -> Result<RecordBatch, Fault> {
        if self.ended && !(self.last_set && self.tail_blank) {
            return Err(Fault::After);
        }
        if !self.sets.contains(&self.spec.read) {
            return Err(Fault::NoSet(self.sets));
        }
        if self.found == 0 {
            return Err(Fault::NoSeries);
        }
        if let Some((_, key)) = self.twice {
            return Err(Fault::Twice(key));
        }
        let fields: Vec<_> =
            self.spec.columns.iter().map(|(label, _, _)| Field::new(label, DataType::Utf8View, false)).collect();
        let arrays: Vec<ArrayRef> =
            self.columns.into_iter().map(|mut column| Arc::new(column.finish()) as ArrayRef).collect();
        Ok(RecordBatch::try_new(Arc::new(Schema::new(fields)), arrays).expect("columns of one length, as checked"))
    }
}

/// The value of *element*'s attribute lxml names *tag*, as `element.get(tag)` reads it.
fn attribute(element: &Element<'_>, tag: &str) -> Option<String> {
    element.attributes().find(|attr| attr.name.writes(tag)).map(|attr| attr.value().into_owned())
}

/// The texts of a series' annotations, one of each type of *kinds* in turn; `None` where they are not those. A
/// series of no annotations element holds none, as one of an empty one does.
fn annotated<'n>(annotated: Option<&'n (bool, Vec<Note>)>, kinds: &[&str]) -> Option<Vec<&'n str>> {
    let Some((blank_before, notes)) = annotated else {
        return kinds.is_empty().then(Vec::new);
    };
    if notes.len() != kinds.len() || !blank_before {
        return None;
    }
    notes
        .iter()
        .zip(kinds)
        .map(|(note, kind)| (note.whole && !note.kind.is_empty() && note.kind == *kind).then_some(note.text.as_str()))
        .collect()
}

/// Read the SDMX-ML 1.0 compact data message *stream* streams (an object whose `read(size)` returns bytes) for *spec*:
/// the data set read's rows, a column a field of the struct's, as `Sdmx.grid` read them through lxml (module docs).
///
/// Returns them as an Arrow stream of one batch. Raises `SdmxError` for a message refused, its args why and what it
/// found; the stream's own error as it raised it; and `ValueError` for no columns.
#[pyfunction]
pub fn read_sdmx(py: Python<'_>, stream: Py<PyAny>, spec: Spec) -> PyResult<Stream> {
    if spec.columns.is_empty() {
        return Err(PyValueError::new_err("one column at least: the series' key"));
    }
    let mut document = Document::new(Source::new(stream));
    document.source().fence = Some(spec.loose);
    let read = py.detach(|| {
        let mut read = Read::new(&spec);
        loop {
            match document.next(|node| read.visit(node)) {
                Ok(Some(visited)) => visited?,
                Ok(None) => return read.finish(),
                Err(stop) => return Err(Fault::Stop(stop)),
            }
            if let Some(started) = read.turned.take() {
                let source = document.source();
                source.fence = if started { None } else { Some(source.offset() + spec.loose) };
            }
        }
    });
    match read {
        Ok(batch) => {
            let schema = batch.schema();
            Ok(Stream::new(vec![batch], schema))
        }
        Err(fault) => Err(fault.raise()),
    }
}

pub fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(read_sdmx, module)?)?;
    module.add("SdmxError", module.py().get_type::<SdmxError>())
}
