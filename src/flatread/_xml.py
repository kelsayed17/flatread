"""An XML document parsed safely, and its records found: a table's rows, at any depth."""

from collections.abc import Mapping, Sequence
from typing import Final

from lxml import etree

from flatread.errors import (
    EmptyBodyError,
    EncodingError,
    LayoutError,
    ReadError,
    TruncatedFileError,
    UnknownLayoutError,
)


def parse_xml(body: bytes) -> etree._Element:
    """Parse *body* as one well-formed XML document, strictly and hardened, returning its root.

    An empty or whitespace-only body raises :class:`~flatread.errors.EmptyBodyError`, and one that is not
    well-formed XML :class:`~flatread.errors.ReadError`. The parser is built per call: construction
    measured 0.42 us against a multi-megabyte download, so sharing one buys nothing. Three of its four flags are lxml
    6.1's defaults, kept explicit so the security posture reads here rather than depending on a version's defaults:

    * ``resolve_entities=False`` (lxml's default is ``'internal'``) is **load-bearing**: lxml still resolves internally
      declared entities by default, so a declared ``&lol;`` would expand into element text. This is the billion-laughs
      guard. (The external-file vector was CVE-2026-41066, fixed in lxml 6.1, hence the dependency's floor.)
    * ``recover=False``, load-bearing too: a cut-off body raises rather than yielding the elements before the cut.
    * ``no_network=True``.
    * ``huge_tree=False``: the flag that would *disable* libxml2's expansion limits stays off.
    """
    if not body.strip():
        msg = "the body is empty"
        raise EmptyBodyError(msg)
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False, recover=False)
    try:
        return etree.XML(body, parser)
    except etree.XMLSyntaxError as exc:
        # libxml2 before 2.14 reads a NUL as the input's end, and so a body holding one as cut short: it is not.
        error = _malformed("the body", exc, None if b"\0" in body else _end(body), cut=b"\0" not in body)
        raise error from exc


#: libxml2's codes for a document that ends inside an element (``XML_ERR_TAG_NOT_FINISHED``), and for bytes no codec of
#: its encoding reads or an encoding no codec reads (``XML_ERR_INVALID_ENCODING``, ``XML_ERR_UNSUPPORTED_ENCODING``).
_CUT: Final = frozenset({77})
_UNDECODED: Final = frozenset({32, 81})
#: libxml2 before 2.14 (lxml's Windows wheels bundle 2.11) gives bytes that are not UTF-8 the code of any character it
#: refuses (``XML_ERR_INVALID_CHAR``, 9), which a NUL takes too; its message alone tells them apart.
_NOT_UTF8: Final = (9, "Input is not proper UTF-8")


def _malformed(what: str, exc: etree.XMLSyntaxError, end: tuple[int, int] | None, *, cut: bool = True) -> ReadError:
    """Return the error for *what* (``the body``, a member) lxml refused as *exc*, of the kind its fault is.

    A body cut inside an element is :class:`~flatread.errors.TruncatedFileError`, as is one whose fault stands at its
    text's *end*, the line and column of its last byte that is no whitespace (``<a><b>1</``: :func:`_end`); bytes its
    encoding does not read are :class:`~flatread.errors.EncodingError`; any other fault a plain
    :class:`~flatread.errors.ReadError`. Where *cut* is false, no fault is taken for a cut.
    """
    msg = f"{what} is not well-formed XML: {exc}"
    code = getattr(exc, "code", None)  # libxml2's error code, which lxml-stubs leaves off XMLSyntaxError
    if code in _UNDECODED or (code == _NOT_UTF8[0] and str(exc).startswith(_NOT_UTF8[1])):
        return EncodingError(msg)
    if cut and (code in _CUT or (end is not None and exc.position >= end)):
        return TruncatedFileError(msg)
    return ReadError(msg)


def _end(body: bytes) -> tuple[int, int]:
    """Return the line (from 1) and column (from 1, in bytes) of *body*'s last byte that is no whitespace."""
    text = body.rstrip()
    return text.count(b"\n") + 1, len(text.rpartition(b"\n")[2])


def _qualified(name: str, namespaces: Mapping[str, str]) -> str:
    """Return *name* as lxml writes it: ``{namespace}local`` for a prefixed ``prefix:local``; raise LayoutError."""
    prefix, colon, local = name.rpartition(":")
    if not colon:
        return name
    if prefix not in namespaces:
        msg = f"the name {name!r} writes the prefix {prefix!r}, which the format's namespaces do not bind"
        raise LayoutError(msg)
    return f"{{{namespaces[prefix]}}}{local}"


def _document(body: bytes, tag: str) -> etree._Element:
    """Parse *body* into its root element, hardened, and check the root is *tag*, or raise ReadError."""
    # shortcut: the whole tree is held, about 15-20 times the body; fine for tables of a few MB, a large one would
    # want lxml's iterparse, clearing each record as it is read.
    root = parse_xml(body)
    if root.tag != tag:
        msg = f"the document's root is <{root.tag}>, not <{tag}>"
        raise UnknownLayoutError(msg)
    return root


def _leaf_records(root: etree._Element, tag: str, labels: Sequence[str]) -> list[list[str | None]]:
    """Return each record's cells under *root*, in order, one per label: the root's *tag* children, each its leaves."""
    if not _blank(root.text):
        msg = f"the <{root.tag}> root holds the text {root.text.strip()[:200]!r} before its first record"
        raise UnknownLayoutError(msg)
    labels = list(labels)
    cells: list[list[str | None]] = []
    for n, record in enumerate(root, 1):
        tags = [child.tag for child in record]
        if record.tag != tag or tags != labels or any(len(child) for child in record):
            msg = f"record {n} is <{record.tag}> of {tags!r}, not <{tag}> of leaf elements {labels!r}"
            raise UnknownLayoutError(msg, row=n)
        if stray := next(
            (text for text in (record.text, record.tail, *(c.tail for c in record)) if not _blank(text)), None
        ):
            msg = f"record {n} holds the text {stray.strip()[:200]!r} beside its leaf elements"
            raise UnknownLayoutError(msg, row=n)
        cells.append([child.text for child in record])
    return cells


def _no_records(root: str, record: str) -> str:
    return f"the <{root}> root holds no <{record}> record"


def _paths(record: str, labels: Sequence[str], namespaces: Mapping[str, str]) -> tuple[etree.XPath, list[etree.XPath]]:
    """Return the *record* XPath and each field's (*labels*), compiled for *namespaces*; raise LayoutError."""
    namespaces = dict(namespaces)  # lxml takes a dict's prefixes alone, not a read-only mapping's
    try:
        return (
            etree.XPath(record, namespaces=namespaces, smart_strings=False),
            [etree.XPath(label, namespaces=namespaces, smart_strings=False) for label in labels],
        )
    except etree.XPathSyntaxError as e:
        msg = f"the record path {record!r} or a field's Label {list(labels)!r} is no XPath: {e}"
        raise LayoutError(msg) from e


def _nested_records(
    root: etree._Element, record: str, paths: tuple[etree.XPath, list[etree.XPath]], labels: Sequence[str]
) -> list[list[str | None]]:
    """Return each record the XPath *record* finds under *root*, each field's cell the text its path finds."""
    record_path, field_paths = paths
    try:
        found = record_path(root)
        records = [element for element in found if etree.iselement(element)] if isinstance(found, list) else []
        if not isinstance(found, list) or len(records) != len(found):
            msg = f"the record path {record!r} finds {found!r}, not elements"
            raise ReadError(msg)
        return [
            [_found(path(element), label, n) for path, label in zip(field_paths, labels, strict=True)]
            for n, element in enumerate(records, 1)
        ]
    except etree.XPathEvalError as e:  # a prefix the namespaces do not bind
        msg = f"a path will not evaluate on the document: {e}"
        raise ReadError(msg) from e


def _blank(text: str | None) -> bool:
    return text is None or not text.strip()


def _found(found: object, label: str, n: int) -> str | None:
    """Return the text an XPath *label* found in record *n*: an attribute's, a leaf element's, an expression's."""
    node: object = found
    if isinstance(found, list):
        if len(found) > 1:
            msg = f"record {n}'s {label!r} finds {len(found)} nodes, not one"
            raise ReadError(msg, row=n, label=label)
        node = found[0] if found else None
    if etree.iselement(node):
        if len(node):
            msg = f"record {n}'s {label!r} is <{node.tag}> holding elements, not text"
            raise ReadError(msg, row=n, label=label)
        return node.findtext(".")  # its own text, as the stubs type it ("" for none)
    if node is None or isinstance(node, str):
        return node
    msg = f"record {n}'s {label!r} finds {node!r}, which is no text"
    raise ReadError(msg, row=n, label=label)
