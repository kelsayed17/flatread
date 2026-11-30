"""XML documents: a table whose records are its root's children (Xml), or records an XPath finds (XmlRecords).

Both parse the body with :func:`flatread._xml.parse_xml` (entities left unexpanded, no network, a cut body refused).
Their grid is every record's text under the struct's labels. A name or path may write a prefix *namespaces* binds
(``mes:Structure``). Building either loads lxml, the ``xml`` extra, or raises ``LayoutError`` naming the extra where it
is not installed: ``XmlRecords`` compiles its paths by lxml as its reader is built.
"""

import dataclasses
import importlib
import typing
from collections.abc import Callable, Mapping, Sequence

import polars as pl

from flatread._columns import Column
from flatread._model import Cells, ReadContext, Stream, TableFinder, _freeze
from flatread._stages import records_of
from flatread.errors import LayoutError, ReadError

if typing.TYPE_CHECKING:
    from lxml import etree

#: An XML document's root, lxml's: an alias, so a signature that names one loads no XML parser.
type Root = etree._Element  # noqa: SLF001 (lxml's element type, as lxml names it)

__all__ = ["Xml", "XmlRecords"]


def _check_lxml(stage: str) -> None:
    """Load lxml, the xml extra, as the XML stage *stage* is built, or raise ``LayoutError`` naming the extra."""
    try:
        importlib.import_module("flatread._xml")
    except ModuleNotFoundError as e:
        msg = f"{stage} reads XML through lxml: install flatread[xml]"
        raise LayoutError(msg) from e


def _qualified(name: str, namespaces: Mapping[str, str]) -> str:
    """Return *name* as lxml writes it: ``{namespace}local`` for a prefixed ``prefix:local``; raise LayoutError."""
    prefix, colon, local = name.rpartition(":")
    if not colon:
        return name
    if prefix not in namespaces:
        msg = f"the name {name!r} writes the prefix {prefix!r}, which the format's namespaces do not bind"
        raise LayoutError(msg)
    return f"{{{namespaces[prefix]}}}{local}"


def _grid(cells: list[list[str | None]], read: ReadContext, root: str, record: str) -> Cells:
    """Return the records' *cells* under the struct's labels, or raise ``ReadError`` for none unless *read* takes it."""
    from flatread._xml import _no_records  # noqa: PLC0415 (the xml extra, which the stage loaded as it was built)

    if not cells and not read.empty:
        raise ReadError(_no_records(root, record))
    labels = [column.label for column in read.columns.values()]
    return records_of(pl.DataFrame(cells, schema=dict.fromkeys(labels, pl.String), orient="row"))


@dataclasses.dataclass(frozen=True, kw_only=True)
class Xml:
    """A clean XML table: a *root* element whose children are *record* elements, each a run of leaf elements.

    Each record's leaves are the struct's labels in order (an element's tag is its label, a namespaced one written
    ``{uri}local``), and each leaf's text its cell. A record of other elements, a leaf holding elements (an unexpanded
    entity is one), or text other than whitespace beside a record or a leaf raises ``UnknownLayoutError``, as does
    another root; no record raises ``ReadError``. *root* and *record* may write a prefix *namespaces* binds; one it
    does not raises ``LayoutError`` when built, as does building one without lxml, the ``xml`` extra.
    """

    #: A document is read in the encoding its XML declaration names: its reader takes no ``Transcoded`` source.
    decodes: typing.ClassVar[bool] = True
    root: str
    record: str
    namespaces: Mapping[str, str] = dataclasses.field(default_factory=dict)

    def __post_init__(self) -> None:
        _check_lxml("Xml")
        _freeze(self)
        self._tags()

    def _tags(self) -> tuple[str, str]:
        return _qualified(self.root, self.namespaces), _qualified(self.record, self.namespaces)

    def grid(self, stream: Stream, read: ReadContext) -> Cells:
        """Return each record's leaves' text, under the struct's labels, every row a record."""
        from flatread._xml import _document, _leaf_records  # noqa: PLC0415 (the xml extra)

        root, record = self._tags()
        labels = [column.label for column in read.columns.values()]
        return _grid(_leaf_records(_document(stream.read(), root), record, labels), read, root, self.record)


@dataclasses.dataclass(frozen=True, kw_only=True)
class XmlRecords:
    """An XML document's records, nested below its *root*: each node the XPath *record* finds from the root.

    Each field's ``Label`` is an XPath from its record to one node: an element, read as its text, or an attribute
    (``@id``, ``state/@postal-code``). A path may climb to an ancestor, whose value is then every record's under it
    (``../@comcode``), or be an expression of text (``local-name()``, the record's own tag). A path finding nothing is
    no value; one finding two nodes, an element holding elements (an unexpanded entity is one) or a value that is no
    text (``count(*)``) raises ``ReadError``, as does a record path finding other than elements or no record at all.
    Another root raises ``UnknownLayoutError``.

    *namespaces* binds the prefixes the root and the paths write: a mapping, or a callable given each body's root
    element that returns the prefixes its paths are read with (a feed whose bodies bind a prefix to one of several
    namespaces), the root then named with no prefix. A path that is no XPath, or a root's prefix that *namespaces*
    does not bind, raises ``LayoutError`` when the reader is built, as does building one without lxml, the ``xml``
    extra, which compiles the paths; a path's prefix that the body's namespaces do not bind raises ``ReadError``, as it
    is evaluated.
    """

    #: A document is read in the encoding its XML declaration names: its reader takes no ``Transcoded`` source.
    decodes: typing.ClassVar[bool] = True
    root: str
    record: str
    namespaces: Mapping[str, str] | Callable[[Root], Mapping[str, str]] = dataclasses.field(default_factory=dict)

    def __post_init__(self) -> None:
        _check_lxml("XmlRecords")
        _freeze(self)
        self._root()

    def _root(self) -> str:
        """Return the root's tag: its name qualified by a mapping *namespaces*, or by none for a callable."""
        return _qualified(self.root, self.namespaces if isinstance(self.namespaces, Mapping) else {})

    def check(self, columns: Sequence[Column], table: TableFinder) -> None:
        """Raise ``LayoutError`` unless the record path and each of *columns*' labels is an XPath."""
        from flatread._xml import _paths  # noqa: PLC0415 (the xml extra)

        del table
        _paths(self.record, [column.label for column in columns], {})  # a prefix binds as each body is read

    def grid(self, stream: Stream, read: ReadContext) -> Cells:
        """Return each record's fields' text, under the struct's labels, every row a record."""
        from flatread._xml import _document, _nested_records, _paths  # noqa: PLC0415 (the xml extra)

        tag = self._root()
        root = _document(stream.read(), tag)
        namespaces = self.namespaces if isinstance(self.namespaces, Mapping) else self.namespaces(root)
        labels = [column.label for column in read.columns.values()]
        paths = _paths(self.record, labels, namespaces)
        return _grid(_nested_records(root, self.record, paths, labels), read, tag, self.record)
