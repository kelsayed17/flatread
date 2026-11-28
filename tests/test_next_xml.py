"""flatread.next's XML formats, Xml and XmlRecords, held to 7.x's XmlFile and NestedXml on the same bodies."""

import io
import re
import typing
import zipfile
from typing import Annotated

import msgspec
import polars as pl
import pytest
from lxml import etree

from flatread import next as fr
from flatread.errors import EmptyBodyError, LayoutError, ReadError, TruncatedFileError, UnknownLayoutError
from flatread.fields import Label
from flatread.markup import NestedXml, XmlFile
from tests.test_flat import _SEAT, _SEATS, _TABLE, _cells, _house, _Record, _Seat, _xml

if typing.TYPE_CHECKING:
    from collections.abc import Callable, Mapping

_XML = fr.Reader(_Record, fr.Xml(root="Table", record="Row"))
_RECORDS = fr.Reader(_Seat, fr.XmlRecords(root="House", record="seats/seat/*"))


def _outcome(read: Callable[[bytes], pl.DataFrame], body: bytes) -> object:
    try:
        return read(body).to_dicts()
    except ReadError as e:
        return type(e)


_TABLES = [
    b'\xef\xbb\xbf<?xml version="1.0"?>\r\n'
    + _xml(_cells(), _cells(Name="b &amp; c", Note="/", Year=" 2009 ", Rate=" ", Open="false")),
    _xml(_cells(Year="2008.5")),
    _xml(_cells(Rate="high")),
    _xml(_cells(Open="yes")),
    _xml(_cells(Day="2008-01-14")),
    _xml(_cells(Name=" ")),
    _xml(_cells(Note="")),
    b" \n",
    b"<Table><Row>",
    b"<Table><Row><Name>a</Name></Row></Table",
    b"<Table><Row><Name>\xff</Name></Row></Table>",
    _xml(_cells(), root="Other"),
    b"<Table><Line>" + _cells().encode() + b"</Line></Table>",
    _xml("<Note>x</Note><Name>a</Name>"),
    _xml(_cells(Note="<b>x</b>")),
    b'<!DOCTYPE Table [<!ENTITY e "boom">]>' + _xml(_cells(Note="&e;")),
    b"<Table/>",
    b"<Table>junk" + _xml(_cells())[7:],
    _xml(_cells() + "junk"),
    _xml("junk" + _cells()),
    _xml(_cells()).replace(b"</Row>", b"</Row>junk"),
    b"<Table>\n  <Row>\n    " + _cells().replace("><", ">\n    <").encode() + b"\n  </Row>\n</Table>\n",
]


@pytest.mark.parametrize("body", _TABLES)
def test_an_xml_table_reads_as_7x_reads_it(body: bytes) -> None:
    assert _outcome(_XML.frame, body) == _outcome(_TABLE.frame, body)


_SEATED = [
    _house(
        _SEAT + '<subcommittee code="AG01" rank="2" chair="true"><info><state postal="AK"/></info></subcommittee>',
        _SEAT,
    ),
    _house(_SEAT.replace("<name>A</name>", "<name></name>")),
    b"<House><seats/></House>",
    _house(_SEAT.replace("<name>A</name>", "<name>A</name><name>B</name>")),
    _house(_SEAT.replace("<name>A</name>", "<name><b>A</b></name>")),
    b'<!DOCTYPE House [<!ENTITY e "boom">]>' + _house(_SEAT.replace(">A<", ">&e;<")),
    _house(_SEAT.replace(' postal="AK"', "")),
    _house(_SEAT.replace('rank="1"', 'rank="first"')),
    _house(_SEAT).replace(b"</House>", b""),
    _house(_SEAT).replace(b"House>", b"Senate>"),
    b"",
]


@pytest.mark.parametrize("body", _SEATED)
def test_xml_records_read_as_7x_reads_them(body: bytes) -> None:
    assert _outcome(_RECORDS.frame, body) == _outcome(_SEATS.frame, body)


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
    assert (
        reader.frame(body).to_dicts()
        == XmlFile(_Pair, root="t", record="r", null_values=["N/A"]).frame(body).to_dicts()
    )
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

    class Flat(XmlFile[Leaf]):
        _namespaces: typing.ClassVar = _NS

    assert table.frame(body).equals(Flat(Leaf, root="m:t", record="m:r").frame(body))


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


class _PerBody(NestedXml[_Id]):
    @typing.override
    def _namespaces_of(self, root: etree._Element) -> Mapping[str, str]:
        return _feed(root)


def _feed(root: etree._Element) -> Mapping[str, str]:
    """Return the prefix a feed's items bind, as SEC's XBRL feed binds ``edgar:`` where each filing declares it."""
    return {"e": next(iter({etree.QName(item).namespace for item in root.iterfind("{*}item")} or {"urn:none"}))}


@pytest.mark.parametrize(
    "body",
    [
        b'<root xmlns:e="urn:v1"><e:item id="1"/><e:item id="2"/></root>',
        b'<root xmlns:e="urn:v2"><e:item id="3"/></root>',
        b'<root xmlns:e="urn:v2"><e:item/></root>',
        b"<root/>",
        b'<other xmlns:e="urn:v1"><e:item id="1"/></other>',
    ],
)
def test_a_callable_binds_prefixes_per_body_as_7x_s_namespaces_of_does(body: bytes) -> None:
    reader = fr.Reader(_Id, fr.XmlRecords(root="root", record="e:item", namespaces=_feed))
    assert _outcome(reader.frame, body) == _outcome(_PerBody(_Id, root="root", record="e:item").frame, body)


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


def test_a_path_that_is_no_xpath_or_a_prefix_unbound_is_refused_when_built() -> None:
    with pytest.raises(LayoutError, match=r"^the record path 'seats\[' or a field's Label .* is no XPath"):
        fr.Reader(_Seat, fr.XmlRecords(root="House", record="seats["))

    class Bad(msgspec.Struct, frozen=True, gc=False):
        id: Annotated[str, Label("@")]

    with pytest.raises(LayoutError, match=r"or a field's Label \['@'\] is no XPath"):
        fr.Reader(Bad, fr.XmlRecords(root="T", record="R"))
    with pytest.raises(LayoutError, match=r"^the name 'mes:Structure' writes the prefix 'mes', which the format's"):
        fr.Xml(root="mes:Structure", record="r")
    with pytest.raises(LayoutError, match=r"writes the prefix 'x'"):
        fr.Xml(root="t", record="x:r")
    with pytest.raises(LayoutError, match=r"writes the prefix 'mes'"):
        fr.XmlRecords(root="mes:Structure", record="r")


def test_an_xml_reader_shows_itself_as_it_was_built() -> None:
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
