"""An XML table read natively into its row struct's fields, through one hardened parser, :func:`parse_xml`.

Both are text tables (:class:`~flatread.core.TextFile`):

* :class:`XmlFile`, a clean XML table: a root element whose children are records, each a run of leaf elements, the
  struct's labels in order (an element's tag is its label), and no text between them but whitespace. It is parsed by
  :func:`parse_xml` (entities left unexpanded, no network, a cut body refused) and held whole. A format's
  ``_namespaces`` binds the prefixes its names write (``mes:Structure``).
* :class:`NestedXml`, a document whose records nest below its root (SDMX's code lists, the House's seats): the record
  is an XPath from the root, and each field's ``Label`` an XPath from its record to one node, an attribute
  (``@id``), a descendant's text (``info/name``) or an ancestor's, every record's under it (``../@comcode``).
"""

import types
import typing
from collections.abc import Collection, Mapping

import msgspec
import polars as pl
from lxml import etree

from flatread._xml import _document, _leaf_records, _nested_records, _no_records, _paths, _qualified, parse_xml
from flatread.core import TextFile
from flatread.errors import (
    ReadError,
)

__all__ = ["NestedXml", "XmlFile", "parse_xml"]


class XmlFile[RowT: msgspec.Struct](TextFile[RowT]):
    """A clean XML table: a root of records, each a run of leaf elements its row struct's labels name, in order.

    A record of other elements, or a leaf holding elements, raises ``ReadError``, as does text other than whitespace
    beside a record or a leaf (``<r><a>x</a>junk<b>1</b></r>``): a leaf's text is its cell, and nothing else is read.
    """

    #: The prefixes the format's names and paths write, each bound to its namespace (``{"str": "http://..."}``).
    _namespaces: typing.ClassVar[Mapping[str, str]] = types.MappingProxyType[str, str]({})

    def __init__(self, row: type[RowT], *, root: str, record: str, null_values: Collection[str] = ()) -> None:
        """Lay out a table of *row*: the document's root element *root*, each of its children a *record* element.

        Each field names its record's element with a :class:`~flatread.fields.Label`; a date or time field
        gives the :class:`~flatread.fields.Format` its text is written in. A name may carry a prefix of
        ``_namespaces`` (``mes:Structure``). Raises ``LayoutError`` for a prefix ``_namespaces`` does not bind, and
        what :class:`TextFile` refuses.
        """
        super().__init__(row, null_values=null_values)
        self._root = self._qualified(root)
        self._record_path = record
        self._record_element = self._record_tag(record)

    def _record_tag(self, record: str) -> str:
        """Return the tag every record is, *record* qualified."""
        return self._qualified(record)

    def _qualified(self, name: str) -> str:
        """Return *name* as lxml writes it: ``{namespace}local`` for a prefixed ``prefix:local``; raise LayoutError."""
        return _qualified(name, self._namespaces)

    def _document(self, body: bytes) -> etree._Element:
        """Parse *body* into its root element, hardened, and check the root is the format's, or raise ReadError."""
        return _document(body, self._root)

    def _rows(self, root: etree._Element) -> list[list[str | None]]:
        """Return each record's cells under *root*, in order, one per label: the root's children, each its leaves."""
        return _leaf_records(root, self._record_element, self._labels)

    @typing.override
    def _cells(self, body: bytes) -> pl.DataFrame:
        root = self._document(body)
        cells = self._rows(root)
        if not cells:
            raise ReadError(_no_records(self._root, self._record_path))
        return pl.DataFrame(cells, schema=dict.fromkeys(self._labels, pl.String), orient="row")


class NestedXml[RowT: msgspec.Struct](XmlFile[RowT]):
    """An XML document whose records nest below its root, each field found by an XPath from its record.

    *record* is the XPath from the root to every record (``members/member``), and each field's ``Label`` the XPath
    from its record to one node: an element, read as its text, or an attribute (``@id``, ``state/@postal-code``). A
    path may climb to an ancestor, whose value is then every record's under it (``../@comcode``), or be an expression
    of text (``local-name()``, the record's own tag). A path finding nothing is no value; one finding two nodes, or an
    element holding elements (an unexpanded entity is one), raises. Paths write the prefixes of ``_namespaces``, or of
    :meth:`_namespaces_of` where a format's bodies bind them otherwise (SEC's ``edgar:``, once ``http``).
    """

    def __init__(self, row: type[RowT], *, root: str, record: str, null_values: Collection[str] = ()) -> None:
        """Lay out *row*'s records at the XPath *record* below the root element *root* (see the class).

        Raises ``LayoutError`` for a path that is no XPath, or what :class:`XmlFile` refuses.
        """
        super().__init__(row, root=root, record=record, null_values=null_values)
        self._compiled = self._paths(self._namespaces)

    @typing.override
    def _record_tag(self, record: str) -> str:
        return record  # an XPath, compiled with the fields'

    def _namespaces_of(self, root: etree._Element) -> Mapping[str, str]:
        """Return the prefixes a body whose root is *root* is read with: the format's ``_namespaces``.

        A format overriding it has its paths compiled again for each body whose prefixes differ from ``_namespaces``:
        a reader keeps nothing of one read for the next.
        """
        del root
        return self._namespaces

    def _paths(self, namespaces: Mapping[str, str]) -> tuple[etree.XPath, list[etree.XPath]]:
        """Return the record's XPath and each field's, compiled for *namespaces*."""
        return _paths(self._record_path, self._labels, namespaces)

    @typing.override
    def _rows(self, root: etree._Element) -> list[list[str | None]]:
        namespaces = self._namespaces_of(root)
        paths = self._compiled if namespaces == self._namespaces else self._paths(namespaces)
        return _nested_records(root, self._record_path, paths, self._labels)


# The readers' rules, which flatread.next's Xml and XmlRecords share: each takes what its reader was built with.
