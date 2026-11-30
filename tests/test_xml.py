"""The XML formats: Xml, a clean table of leaf elements, and XmlRecords, records found by XPath."""

import datetime as dt
import io
import re
import typing
import zipfile
from typing import Annotated

import msgspec
import polars as pl
import pytest
from lxml import etree

import flatread as fr
from flatread.errors import (
    EmptyBodyError,
    EncodingError,
    LayoutError,
    ReadError,
    TruncatedFileError,
    UnknownLayoutError,
)
from flatread.fields import Format, Label

if typing.TYPE_CHECKING:
    from collections.abc import Callable, Mapping


class _Record(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, Label("Name")]
    note: Annotated[str | None, Label("Note")]
    year: Annotated[int, Label("Year")]
    rate: Annotated[float | None, Label("Rate")]
    open: Annotated[bool, Label("Open")]
    day: Annotated[dt.date, Label("Day"), Format("%-m/%-d/%Y")]


def _xml(*records: str, root: str = "Table") -> bytes:
    """Return a document of *root* holding *records*, each a record's inner XML."""
    return f"<{root}>{''.join(f'<Row>{r}</Row>' for r in records)}</{root}>".encode()


def _cells(**cells: str) -> str:
    """Return a record's elements, the defaults with *cells* replaced, in the struct's order."""
    values = {"Name": "a", "Note": "x", "Year": "2008", "Rate": "1.5", "Open": "true", "Day": "1/14/2008"} | cells
    return "".join(f"<{tag}>{text}</{tag}>" if text != "/" else f"<{tag}/>" for tag, text in values.items())


class _Seat(msgspec.Struct, frozen=True, gc=False):
    district: Annotated[str, Label("../@district")]
    code: Annotated[str, Label("@code")]
    rank: Annotated[int, Label("@rank")]
    name: Annotated[str | None, Label("info/name")]
    state: Annotated[str, Label("info/state/@postal")]
    kind: Annotated[str, Label("local-name()")]
    sworn: Annotated[dt.date | None, Label("info/sworn/@date"), Format("%Y%m%d")]
    chair: Annotated[bool, Label("@chair")] = False


_SEAT = (
    '<committee code="AG" rank="1"><info><name>A</name><state postal="AK"/><sworn date="20250103"/></info></committee>'
)


def _house(*seats: str) -> bytes:
    """Return a House of *seats*, each a seat's inner XML, the first in district 1, the second in 2."""
    inner = "".join(f'<seat district="{n}">{seat}</seat>' for n, seat in enumerate(seats, 1))
    return f"<House><seats>{inner}</seats></House>".encode()


_XML = fr.Reader(_Record, fr.Xml(root="Table", record="Row"))
_RECORDS = fr.Reader(_Seat, fr.XmlRecords(root="House", record="seats/seat/*"))


def _check(
    read: Callable[[bytes], pl.DataFrame], body: bytes, outcome: pl.DataFrame | tuple[type[ReadError], str]
) -> None:
    """Check that *read* reads *body* as *outcome*'s frame, or raises *outcome*'s error, its words matching."""
    if isinstance(outcome, pl.DataFrame):
        assert read(body).to_dicts() == outcome.to_dicts()
        return
    error, words = outcome
    with pytest.raises(error, match=words) as raised:
        read(body)
    assert type(raised.value) is error


# libxml2 words the rest, where the document breaks, and an lxml release may reword it: flatread's words are pinned.
_NOT_WELL_FORMED = r"^the body is not well-formed XML: "
_LEAVES = r"\['Name', 'Note', 'Year', 'Rate', 'Open', 'Day'\]"
_TABLE_SCHEMA = {
    "name": pl.String,
    "note": pl.String,
    "year": pl.Int64,
    "rate": pl.Float64,
    "open": pl.Boolean,
    "day": pl.Date,
}
_TABLES = [
    (
        b'\xef\xbb\xbf<?xml version="1.0"?>\r\n'
        + _xml(_cells(), _cells(Name="b &amp; c", Note="/", Year=" 2009 ", Rate=" ", Open="false")),
        pl.DataFrame(
            {
                "name": ["a", "b & c"],
                "note": ["x", None],
                "year": [2008, 2009],
                "rate": [1.5, None],
                "open": [True, False],
                "day": [dt.date(2008, 1, 14), dt.date(2008, 1, 14)],
            },
            schema=_TABLE_SCHEMA,
        ),
    ),
    (_xml(_cells(Year="2008.5")), (ReadError, r"^the 'Year' cell '2008\.5' is not a whole number: row 1$")),
    (_xml(_cells(Rate="high")), (ReadError, r"^the 'Rate' cell 'high' is not a number: row 1$")),
    (_xml(_cells(Open="yes")), (ReadError, r"^the 'Open' cell 'yes' is not a true or false: row 1$")),
    (
        _xml(_cells(Day="2008-01-14")),
        (ReadError, r"^the 'Day' cell '2008-01-14' is not a date written %-m/%-d/%Y: row 1$"),
    ),
    (
        _xml(_cells(Name=" ")),
        (
            ReadError,
            (
                r"^the \['Name'\] columns have an empty cell, a short row or no column, and every cell holds a value: "
                r"row 1$"
            ),
        ),
    ),
    (
        _xml(_cells(Note="")),
        pl.DataFrame(
            {
                "name": ["a"],
                "note": [None],
                "year": [2008],
                "rate": [1.5],
                "open": [True],
                "day": [dt.date(2008, 1, 14)],
            },
            schema=_TABLE_SCHEMA,
        ),
    ),
    (b" \n", (EmptyBodyError, r"^the body is empty$")),
    (b"<Table><Row>", (TruncatedFileError, _NOT_WELL_FORMED)),
    (b"<Table><Row><Name>a</Name></Row></Table", (TruncatedFileError, _NOT_WELL_FORMED)),
    (b"<Table><Row><Name>\xff</Name></Row></Table>", (EncodingError, _NOT_WELL_FORMED)),
    (_xml(_cells(), root="Other"), (UnknownLayoutError, r"^the document's root is <Other>, not <Table>$")),
    (
        b"<Table><Line>" + _cells().encode() + b"</Line></Table>",
        (UnknownLayoutError, rf"^record 1 is <Line> of {_LEAVES}, not <Row> of leaf elements {_LEAVES}$"),
    ),
    (
        _xml("<Note>x</Note><Name>a</Name>"),
        (UnknownLayoutError, rf"^record 1 is <Row> of \['Note', 'Name'\], not <Row> of leaf elements {_LEAVES}$"),
    ),
    (
        _xml(_cells(Note="<b>x</b>")),
        (UnknownLayoutError, rf"^record 1 is <Row> of {_LEAVES}, not <Row> of leaf elements {_LEAVES}$"),
    ),
    (
        b'<!DOCTYPE Table [<!ENTITY e "boom">]>' + _xml(_cells(Note="&e;")),
        (UnknownLayoutError, rf"^record 1 is <Row> of {_LEAVES}, not <Row> of leaf elements {_LEAVES}$"),
    ),
    (b"<Table/>", (ReadError, r"^the <Table> root holds no <Row> record$")),
    (
        b"<Table>junk" + _xml(_cells())[7:],
        (UnknownLayoutError, r"^the <Table> root holds the text 'junk' before its first record$"),
    ),
    (_xml(_cells() + "junk"), (UnknownLayoutError, r"^record 1 holds the text 'junk' beside its leaf elements$")),
    (_xml("junk" + _cells()), (UnknownLayoutError, r"^record 1 holds the text 'junk' beside its leaf elements$")),
    (
        _xml(_cells()).replace(b"</Row>", b"</Row>junk"),
        (UnknownLayoutError, r"^record 1 holds the text 'junk' beside its leaf elements$"),
    ),
    (
        b"<Table>\n  <Row>\n    " + _cells().replace("><", ">\n    <").encode() + b"\n  </Row>\n</Table>\n",
        pl.DataFrame(
            {
                "name": ["a"],
                "note": ["x"],
                "year": [2008],
                "rate": [1.5],
                "open": [True],
                "day": [dt.date(2008, 1, 14)],
            },
            schema=_TABLE_SCHEMA,
        ),
    ),
]


@pytest.mark.parametrize(("body", "outcome"), _TABLES)
def test_an_xml_table_reads_each_record_typed_or_raises(
    body: bytes, outcome: pl.DataFrame | tuple[type[ReadError], str]
) -> None:
    _check(_XML.frame, body, outcome)


_SEAT_SCHEMA = {
    "district": pl.String,
    "code": pl.String,
    "rank": pl.Int64,
    "name": pl.String,
    "state": pl.String,
    "kind": pl.String,
    "sworn": pl.Date,
    "chair": pl.Boolean,
}
_SEATED = [
    (
        _house(
            _SEAT + '<subcommittee code="AG01" rank="2" chair="true"><info><state postal="AK"/></info></subcommittee>',
            _SEAT,
        ),
        pl.DataFrame(
            {
                "district": ["1", "1", "2"],
                "code": ["AG", "AG01", "AG"],
                "rank": [1, 2, 1],
                "name": ["A", None, "A"],
                "state": ["AK", "AK", "AK"],
                "kind": ["committee", "subcommittee", "committee"],
                "sworn": [dt.date(2025, 1, 3), None, dt.date(2025, 1, 3)],
                "chair": [False, True, False],
            },
            schema=_SEAT_SCHEMA,
        ),
    ),
    (
        _house(_SEAT.replace("<name>A</name>", "<name></name>")),
        pl.DataFrame(
            {
                "district": ["1"],
                "code": ["AG"],
                "rank": [1],
                "name": [None],
                "state": ["AK"],
                "kind": ["committee"],
                "sworn": [dt.date(2025, 1, 3)],
                "chair": [False],
            },
            schema=_SEAT_SCHEMA,
        ),
    ),
    (b"<House><seats/></House>", (ReadError, r"^the <House> root holds no <seats/seat/\*> record$")),
    (
        _house(_SEAT.replace("<name>A</name>", "<name>A</name><name>B</name>")),
        (ReadError, r"^record 1's 'info/name' finds 2 nodes, not one$"),
    ),
    (
        _house(_SEAT.replace("<name>A</name>", "<name><b>A</b></name>")),
        (ReadError, r"^record 1's 'info/name' is <name> holding elements, not text$"),
    ),
    (
        b'<!DOCTYPE House [<!ENTITY e "boom">]>' + _house(_SEAT.replace(">A<", ">&e;<")),
        (ReadError, r"^record 1's 'info/name' is <name> holding elements, not text$"),
    ),
    (
        _house(_SEAT.replace(' postal="AK"', "")),
        (
            ReadError,
            (
                r"^the \['info/state/@postal'\] columns have an empty cell, a short row or no column, and every cell "
                r"holds a value: row 1$"
            ),
        ),
    ),
    (
        _house(_SEAT.replace('rank="1"', 'rank="first"')),
        (ReadError, r"^the '@rank' cell 'first' is not a whole number: row 1$"),
    ),
    (_house(_SEAT).replace(b"</House>", b""), (TruncatedFileError, _NOT_WELL_FORMED)),
    (
        _house(_SEAT).replace(b"House>", b"Senate>"),
        (UnknownLayoutError, r"^the document's root is <Senate>, not <House>$"),
    ),
    (b"", (EmptyBodyError, r"^the body is empty$")),
]


@pytest.mark.parametrize(("body", "outcome"), _SEATED)
def test_xml_records_read_each_field_by_its_path_or_raise(
    body: bytes, outcome: pl.DataFrame | tuple[type[ReadError], str]
) -> None:
    _check(_RECORDS.frame, body, outcome)


class _Pair(msgspec.Struct, frozen=True, gc=False):
    a: Annotated[str, Label("a")]
    n: Annotated[int | None, Label("n")]


_PAIRS = fr.Reader(_Pair, fr.Xml(root="t", record="r"))


@pytest.mark.parametrize(
    ("body", "error", "words"),
    [
        (b"<t><r><a>x</a>junk<n>12</n></r></t>", UnknownLayoutError, r"^record 1 holds the text 'junk' beside its"),
        (b"<t><r>junk<a>x</a><n>12</n></r></t>", UnknownLayoutError, r"^record 1 holds the text 'junk'"),
        (b"<t><r><a>x</a><n>12</n></r>junk</t>", UnknownLayoutError, r"^record 1 holds the text 'junk'"),
        (b"<t>junk<r><a>x</a><n>12</n></r></t>", UnknownLayoutError, r"^the <t> root holds the text 'junk' before"),
        (b"<t><q><a>x</a><n>1</n></q></t>", UnknownLayoutError, r"^record 1 is <q> of \['a', 'n'\], not <r> of leaf"),
        (b"<t><r><n>1</n><a>x</a></r></t>", UnknownLayoutError, r"^record 1 is <r> of \['n', 'a'\]"),
        (b"<t><r><a><b>x</b></a><n>1</n></r></t>", UnknownLayoutError, r"^record 1 is <r> of \['a', 'n'\]"),
        (b"<u/>", UnknownLayoutError, r"^the document's root is <u>, not <t>$"),
        (b"<t/>", ReadError, r"^the <t> root holds no <r> record$"),
        (b"<t><r><a>x</a><n>1</n></r>", TruncatedFileError, r"^the body is not well-formed XML: "),
        (b"  ", EmptyBodyError, r"^the body is empty$"),
    ],
    ids=[
        "text between leaves",
        "text before the leaves",
        "text after a record",
        "text before the records",
        "another record",
        "the leaves out of order",
        "a leaf holding elements",
        "another root",
        "no records",
        "cut",
        "empty",
    ],
)
def test_an_xml_table_that_is_not_its_table_raises(body: bytes, error: type[ReadError], words: str) -> None:
    with pytest.raises(error, match=words) as raised:
        _PAIRS.frame(body)
    assert type(raised.value) is error


def test_an_xml_table_reads_whitespace_beside_its_records_as_no_text_and_its_null_words_as_no_value() -> None:
    body = b"<t>\n  <r>\n    <a>x</a>\n    <n>12</n>\n  </r>\n  <r><a>y</a><n>N/A</n></r>\n</t>\n"
    reader = fr.Reader(_Pair, fr.Xml(root="t", record="r"), null_values=["N/A"])
    assert reader.rows(body) == [_Pair("x", 12), _Pair("y", None)]
    expected = pl.DataFrame({"a": ["x", "y"], "n": [12, None]}, schema={"a": pl.String, "n": pl.Int64})
    assert reader.frame(body).to_dicts() == expected.to_dicts()
    with pytest.raises(ReadError, match="the 'n' cell 'N/A' is not a whole number"):
        _PAIRS.frame(body)


def test_a_table_of_no_records_is_an_answer_where_the_reader_takes_one() -> None:
    assert fr.Reader(_Pair, fr.Xml(root="t", record="r"), empty=True).rows(b"<t/>") == []
    empty = fr.Reader(_Id, fr.XmlRecords(root="t", record="r"), empty=True)
    assert empty.frame(b"<t/>").schema == pl.Schema({"id": pl.String})


_NS = {"m": "urn:m", "n": "urn:n"}


class _Named(msgspec.Struct, frozen=True, gc=False):
    id: Annotated[str, Label("@id")]
    name: Annotated[str, Label("n:Name[@xml:lang='en']")]


_FLOWS = (
    b'<m:Doc xmlns:m="urn:m" xmlns:n="urn:n"><m:Flows><n:Flow id="X"><n:Name xml:lang="de">x</n:Name>'
    b'<n:Name xml:lang="en">Ex</n:Name></n:Flow></m:Flows></m:Doc>'
)


def test_names_and_paths_write_the_prefixes_namespaces_binds() -> None:
    reader = fr.Reader(_Named, fr.XmlRecords(root="m:Doc", record="m:Flows/n:Flow", namespaces=_NS))
    assert reader.rows(_FLOWS) == [_Named("X", "Ex")]

    class Leaf(msgspec.Struct, frozen=True, gc=False):
        a: Annotated[str, Label("{urn:n}a")]

    body = b'<m:t xmlns:m="urn:m" xmlns:n="urn:n"><m:r><n:a>x</n:a></m:r></m:t>'
    table = fr.Reader(Leaf, fr.Xml(root="m:t", record="m:r", namespaces=_NS))
    assert table.rows(body) == [Leaf("x")]
    assert table.frame(body).equals(pl.DataFrame({"a": ["x"]}, schema={"a": pl.String}))


class _Id(msgspec.Struct, frozen=True, gc=False):
    id: Annotated[str, Label("@id")]


def test_a_callable_binds_each_bodys_own_prefixes_and_the_reader_keeps_nothing_of_a_read() -> None:
    def bound(root: etree._Element) -> Mapping[str, str]:
        return {"e": root.nsmap["e"]}

    reader = fr.Reader(_Id, fr.XmlRecords(root="root", record="e:item", namespaces=bound))
    held = repr(reader)
    for n in range(20):
        assert reader.rows(f'<root xmlns:e="urn:v{n}"><e:item id="{n}"/></root>'.encode()) == [_Id(str(n))]
    assert repr(reader) == held
    with pytest.raises(UnknownLayoutError, match=r"^the document's root is <other>, not <root>$"):
        reader.rows(b'<other xmlns:e="urn:v"><e:item id="1"/></other>')
    with pytest.raises(LayoutError, match="writes the prefix 'x', which the format's namespaces do not bind"):
        fr.XmlRecords(root="x:root", record="e:item", namespaces=bound)


def _feed(root: etree._Element) -> Mapping[str, str]:
    """Return the prefix a feed's items bind, as SEC's XBRL feed binds ``edgar:`` where each filing declares it."""
    return {"e": next(iter({etree.QName(item).namespace for item in root.iterfind("{*}item")} or {"urn:none"}))}


@pytest.mark.parametrize(
    ("body", "outcome"),
    [
        (
            b'<root xmlns:e="urn:v1"><e:item id="1"/><e:item id="2"/></root>',
            pl.DataFrame({"id": ["1", "2"]}, schema={"id": pl.String}),
        ),
        (b'<root xmlns:e="urn:v2"><e:item id="3"/></root>', pl.DataFrame({"id": ["3"]}, schema={"id": pl.String})),
        (
            b'<root xmlns:e="urn:v2"><e:item/></root>',
            (
                ReadError,
                (
                    r"^the \['@id'\] columns have an empty cell, a short row or no column, and every cell holds a "
                    r"value: row 1$"
                ),
            ),
        ),
        (b"<root/>", (ReadError, r"^the <root> root holds no <e:item> record$")),
        (
            b'<other xmlns:e="urn:v1"><e:item id="1"/></other>',
            (UnknownLayoutError, r"^the document's root is <other>, not <root>$"),
        ),
    ],
)
def test_a_callable_binds_prefixes_per_body(body: bytes, outcome: pl.DataFrame | tuple[type[ReadError], str]) -> None:
    _check(fr.Reader(_Id, fr.XmlRecords(root="root", record="e:item", namespaces=_feed)).frame, body, outcome)


def test_a_path_s_prefix_no_namespace_binds_raises_as_it_is_read() -> None:
    reader = fr.Reader(_Seat, fr.XmlRecords(root="House", record="x:seats"))
    with pytest.raises(ReadError, match=r"^a path will not evaluate on the document"):
        reader.rows(_house(_SEAT))


@pytest.mark.parametrize(
    ("label", "body", "words"),
    [
        ("count(*)", b"<T><R/></T>", r"^record 1's 'count\(\*\)' finds 0.0, which is no text$"),
        ("x", b"<T><R><x/><x/></R></T>", r"^record 1's 'x' finds 2 nodes, not one$"),
        ("x", b"<T><R><x><y/></x></R></T>", r"^record 1's 'x' is <x> holding elements, not text$"),
    ],
)
def test_a_path_that_finds_no_one_text_raises(label: str, body: bytes, words: str) -> None:
    class Found(msgspec.Struct, frozen=True, gc=False):
        value: Annotated[str, Label(label)]

    with pytest.raises(ReadError, match=words):
        fr.Reader(Found, fr.XmlRecords(root="T", record="R")).rows(body)


def test_a_path_that_finds_nothing_is_no_value() -> None:
    class Found(msgspec.Struct, frozen=True, gc=False):
        id: Annotated[str, Label("@id")]
        name: Annotated[str | None, Label("name")]

    reader = fr.Reader(Found, fr.XmlRecords(root="T", record="R"), null_values=["-"])
    assert reader.rows(b'<T><R id="a"/><R id="b"><name>-</name></R><R id="c"><name>c</name></R></T>') == [
        Found("a", None),
        Found("b", None),
        Found("c", "c"),
    ]


def test_a_record_path_that_finds_no_elements_raises() -> None:
    reader = fr.Reader(_Seat, fr.XmlRecords(root="House", record="seats/seat/@district"))
    with pytest.raises(ReadError, match=r"^the record path 'seats/seat/@district' finds \['1'\], not elements$"):
        reader.rows(_house(_SEAT))


def test_a_prefix_unbound_is_refused_when_built_and_a_path_that_is_no_xpath_as_any_body_is_read() -> None:
    # lxml compiles the paths as a body is read, so a reader built loads no XML parser: until 2026-11-29 it compiled
    # them as the reader was built.
    reader = fr.Reader(_Seat, fr.XmlRecords(root="House", record="seats["))
    for body in (_house(_SEAT), b"<Other/>", b""):
        with pytest.raises(LayoutError, match=r"^the record path 'seats\[' or a field's Label .* is no XPath"):
            reader.rows(body)

    class Bad(msgspec.Struct, frozen=True, gc=False):
        id: Annotated[str, Label("@")]

    with pytest.raises(LayoutError, match=r"or a field's Label \['@'\] is no XPath"):
        fr.Reader(Bad, fr.XmlRecords(root="T", record="R")).rows(b"<T/>")
    with pytest.raises(LayoutError, match=r"^the name 'mes:Structure' writes the prefix 'mes', which the format's"):
        fr.Xml(root="mes:Structure", record="r")
    with pytest.raises(LayoutError, match=r"writes the prefix 'x'"):
        fr.Xml(root="t", record="x:r")
    with pytest.raises(LayoutError, match=r"writes the prefix 'mes'"):
        fr.XmlRecords(root="mes:Structure", record="r")


def test_an_xml_reader_shows_itself_as_it_was_built() -> None:
    # Its namespaces are its own copy, read-only, shown as a dict.
    assert repr(_PAIRS) == "Reader(_Pair, Xml(root='t', record='r', namespaces={}))"


class _Sourced(msgspec.Struct, frozen=True, gc=False):
    id: Annotated[str, Label("@id")]
    source: str


def test_a_field_a_stage_states_is_no_record_s_cell() -> None:
    # A format that lays its cells out by the struct lays out none for a field a finder or a part's name states.
    given = fr.Reader(_Sourced, fr.XmlRecords(root="t", record="r"), table=fr.Given({"source": "S"}))
    assert given.rows(b'<t><r id="1"/><r id="2"/></t>') == [_Sourced("1", "S"), _Sourced("2", "S")]
    body = io.BytesIO()
    with zipfile.ZipFile(body, "w") as archive:
        for name in ("a", "b"):
            archive.writestr(
                zipfile.ZipInfo(f"{name}.xml", date_time=(2026, 1, 1, 0, 0, 0)), f'<t><r id="{name}1"/></t>'
            )
    parts = fr.Reader(
        _Sourced, fr.XmlRecords(root="t", record="r"), source=fr.Zip(re.compile(r"(?P<source>\w+)\.xml"), every=True)
    )
    assert parts.rows(body.getvalue()) == [_Sourced("a1", "a"), _Sourced("b1", "b")]
