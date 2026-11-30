"""An HTML page parsed safely, its tables' cells and links read as their text."""

import codecs
import re
from typing import Final

from lxml.etree import fromstring
from lxml.html import HtmlElement, HTMLParser
from scrapling.parser import Selector

from flatread._columns import _count, _exported
from flatread._model import Element
from flatread.errors import (
    EncodingError,
    RaggedRowError,
    ReadError,
    UnknownLayoutError,
)


def parse_html(markup: str | bytes) -> Element | None:
    """Parse *markup* leniently, returning ``None`` when there is nothing to parse.

    Accepts a whole page or a bare fragment. Scrapling wraps a fragment in ``<html><body>``, so the root is always
    ``<html>`` and a caller selects what it wants with ``css`` (``doc.css("table")`` finds a bare-table fragment as
    readily as a full page). An empty or whitespace-only body is returned as ``None`` BEFORE Scrapling sees it, because
    Scrapling would parse it as an empty ``<html/>`` and the caller could not tell "the page is empty" from "the page
    has no table".

    A body with markup but no element (a doctype, a comment, a processing instruction, CDATA, a stray end tag) is
    ``None`` as well: lxml parses it to no root.

    The parse is Scrapling's own, done here and handed to it as ``root``, because one of its settings is not
    Scrapling's to give: ``encoding=None`` lets lxml honor the page's ``<meta charset>``, where Scrapling's
    ``encoding`` is typed ``str`` and its ``"utf-8"`` overrides the page. The rest are Scrapling's: ``recover``,
    ``remove_blank_text`` and ``compact``, with NUL deleted first and a ``str`` body stripped. ``huge_tree=False``
    keeps libxml2's limits, and comments are kept (``keep_comments``) so the text runs around one are not merged.
    ``adaptive`` stays at its default, off, so no fingerprint store is built and Scrapling logs nothing.

    A ``bytes`` page that declares no encoding, neither a byte-order mark nor a ``<meta>`` charset in its head
    (libxml2 honors a ``<meta charset>`` past the WHATWG prescan's first 1024 bytes, after a long ``<style>`` or
    ``<script>``), is UTF-8, as the web serves a page today: libxml2 would fall back to Latin-1 and read UTF-8 text
    as mojibake. A declared charset is honored as declared, and libxml2 decodes the page in it, but first Python does,
    strictly: a byte that is not that charset (libxml2 reads one as U+FFFD), or a charset Python does not know, raises
    :class:`~flatread.errors.ReadError` naming it, as a byte that is not UTF-8 does on a page that declares nothing.
    """
    if not markup.strip():
        return None
    if isinstance(markup, str):
        body: str | bytes = markup.strip().replace(chr(0), "")
        encoding = None
    else:
        body = markup.replace(bytes(1), b"")
        encoding = _declared_or_utf8(markup)
    parser = HTMLParser(
        recover=True,
        remove_blank_text=True,
        remove_comments=False,
        encoding=encoding,
        compact=True,
        huge_tree=False,
    )
    root = fromstring(body, parser=parser, base_url="")
    if not isinstance(root, HtmlElement):  # nothing to parse; an HTMLParser builds every element as an HtmlElement
        return None
    return Selector(root=root, keep_comments=True)


#: The byte-order marks libxml2 reads an encoding from, each the encoding it declares.
_BOMS: Final = {codecs.BOM_UTF8: "utf-8-sig", codecs.BOM_UTF16_LE: "utf-16-le", codecs.BOM_UTF16_BE: "utf-16-be"}
#: An encoding a page declares in its markup, its name the group: a ``<meta>`` tag's ``charset``, either form
#: (``<meta charset>`` or an ``http-equiv`` Content-Type's ``charset=``). Text that only mentions ``charset=``
#: declares nothing. An XML declaration's ``encoding`` is none, as in WHATWG's prescan: libxml2's HTML parser does not
#: read it. ``[^<>]``, not ``[^>]``: a search from each ``<meta`` stops at the next tag, so the scan is linear.
_DECLARED: Final = re.compile(rb"<meta\b[^<>]*\bcharset\s*=\s*[\"']?\s*([^\s\"'<>;]*)", re.IGNORECASE)
#: Where the head ends: a declaration is read before it, as libxml2 reads one anywhere in ``<head>``.
_HEAD_END: Final = re.compile(rb"</head\b|<body\b", re.IGNORECASE)
#: How far a page without a ``</head>`` or ``<body>`` is searched, as WHATWG's prescan reads the first 1024 bytes.
_PRESCAN: Final = 2048


def _declared_or_utf8(body: bytes) -> str | None:
    """Return ``None`` when *body* declares its encoding (lxml reads it), else ``"utf-8"``, having checked it is.

    The declaration is a byte-order mark, or a ``<meta>`` tag's in the head: before ``</head>`` or ``<body>``, or in
    the first :data:`_PRESCAN` bytes of a page that writes neither. *body* is decoded in the charset it declares, or
    UTF-8, strictly: a charset Python does not know, or one stray byte that is not it, raises.
    """
    head = body[: end.start()] if (end := _HEAD_END.search(body)) else body[:_PRESCAN]
    declared = next((name for mark, name in _BOMS.items() if body.startswith(mark)), None)
    if declared is None and (found := _DECLARED.search(head)) is not None:
        declared = found[1].decode("latin-1")
    try:
        body.decode("utf-8" if declared is None else declared)
    except LookupError:  # no codec, or one that is no text encoding (``base64``)
        msg = f"the page declares the charset {declared!r}, which is no charset Python reads"
        raise EncodingError(msg) from None
    except UnicodeDecodeError as exc:
        msg = (
            f"the page declares the charset {declared!r} and byte {exc.start} is not {declared}"
            if declared is not None
            else f"the page declares no charset and byte {exc.start} is not UTF-8"
        )
        raise EncodingError(msg) from None
    return None if declared is not None else "utf-8"


#: A run of the whitespace a page collapses as it renders its text: HTML's, ASCII's alone (a no-break space is none).
_COLLAPSED: Final = re.compile(r"[ \t\n\f\r]+")


def cell_text(el: Element) -> str:
    """Return *el*'s text as the page renders it: its runs as written, a ``<br>`` a space, each run of whitespace one.

    ``Salt <b>Lake</b> City`` is ``Salt Lake City`` and ``New<br>York`` is ``New York``; the ends are stripped (of a
    no-break space too, so a cell of ``&nbsp;`` alone is empty), and one inside the text stays U+00A0. Script and style
    text is the cell's, a comment's is not, and the element's own tail (the text after its closing tag) is never read.
    """
    runs = (" " if part.tag == "br" else str(part) for part in el.xpath(".//text() | .//br"))
    return _COLLAPSED.sub(" ", "".join(runs)).strip()


def _runs(el: Element) -> list[str]:
    """*el*'s text runs, each descendant text node stripped, the blank ones left out: a cell of one value holds one."""
    return [run for node in el.xpath(".//text()") if (run := str(node).strip())]


def cells(row: Element) -> list[Element]:
    """Every ``<td>`` / ``<th>`` under *row*, in document order: recursive, like bs4's ``find_all(["td", "th"])``.

    A nested table's cells are included. Document order (the CSS group compiles to one XPath union) is what lets a
    mixed header row zip against its columns correctly.
    """
    return list(row.css("td, th"))


def rows(table: Element) -> list[Element]:
    """Every ``<tr>`` under *table*, in document order. Callers slice ``[1:]`` to skip the header row.

    A table that holds another ``<table>`` raises :class:`~flatread.errors.ReadError`, naming the table's
    header: the inner table's rows would read as the outer one's, and the outer cell's text would run the inner table's
    cells together. No recorded page nests one (measured 2026-11-06 over every page fixture: one level deep in all).
    """
    found = list(table.css("tr"))
    if table.xpath(".//table"):
        header = [cell_text(c) for c in cells(found[0])] if found else []
        msg = f"the table under header {header!r} holds another table"
        raise UnknownLayoutError(msg)
    return found


def table_header(table: Element) -> list[str] | None:
    """Return the table's header: the first ``<tr>``'s cell text, in document order.

    Returns ``None`` when the element carries no ``<tr>`` at all (nothing to key against), which callers read as
    no-data. Reads and never judges: a repeated column name or a nested table is the read's to refuse, as a format
    reads each table's header to find the one it reads, and a table it does not read must not fail the page.
    """
    first = table.css("tr").first
    if first is None:
        return None
    return [cell_text(c) for c in cells(first)]


def table_cells(table: Element, columns: list[str]) -> tuple[list[list[Element]], list[int]]:
    """Return *table*'s rows after the first as their cells under *columns* (from :func:`table_header`).

    Returns one list of cell elements per ``<tr>`` with cells, and each row's number, which an error names a row by:
    its place among the rows with cells, from 1 under the header, as the typing numbers a row. A ``<tr>`` with no
    cells is no row (Farside's live flow table carries one), nor is a ``<tfoot>``'s: a table's footer states its
    totals, which are no records. Two shapes are refused rather than read, because reading either loses data silently:

    * a row with more or fewer cells than *columns* raises :class:`~flatread.errors.RaggedRowError`, naming the row:
      the extra cells have no column to land under, and a short row's cells cannot be placed;
    * a table that holds another table raises :class:`~flatread.errors.UnknownLayoutError`, naming its header: the
      inner table's rows would read as the outer one's.
    """
    read: list[list[Element]] = []
    for tr in rows(table)[1:]:
        if not (found := cells(tr)) or tr.xpath("ancestor::tfoot"):
            continue
        if len(found) != len(columns):
            values, row = [cell_text(c) for c in found], len(read) + 1
            msg = f"row {row} of the table under header {columns!r} has {_count(len(values), 'cell')}: {values!r}"
            raise RaggedRowError(msg, row=row)
        read.append(found)
    return read, list(range(1, len(read) + 1))


def anchor(cell: Element) -> Element:
    """Return *cell*'s one link: the cell itself if it is an ``<a>``, else its one ``<a>``; another count raises."""
    if cell.tag == "a":
        return cell
    found = list(cell.css("a"))
    if len(found) != 1:
        msg = f"holds {len(found)} links, not one: {cell_text(cell)!r}"
        raise ReadError(msg)
    return found[0]


def href(cell: Element) -> str:
    """Return the ``href`` of *cell*'s one link (:func:`anchor`): ``""``, no value, for a cell with no link or none."""
    if cell.tag != "a" and not cell.css("a"):
        return ""
    # Scrapling hands an attribute back as its own ``str`` subclass, which a struct keeps, so it is made a plain one.
    return str(anchor(cell).attrib.get("href") or "")


def _one_run(cell: Element, label: str, number: int) -> str:
    """Return *cell*'s one text run, or raise ``ReadError`` naming the cell where markup splits it (see ``_value``)."""
    if len(runs := _runs(cell)) > 1:
        msg = f"row {number}: its {label!r} cell holds the text runs {runs!r}, not one"
        raise ReadError(msg, row=number, label=label)
    return "".join(runs)


#: A table's start or end tag (the group: ``b""`` or ``b"/"``), or a comment, whose tags are none; an unclosed comment
#: runs to the end, as libxml2 reads one.
_TABLE_TAGS: Final = re.compile(rb"<!--.*?(?:-->|\Z)|<(/?)table[\s/>]", re.IGNORECASE | re.DOTALL)


def _unclosed(body: bytes) -> bool:
    """Return whether a ``<table>`` in *body* has no ``</table>`` after it: a cut page (a stray one closes none)."""
    tables = 0
    for tag in _TABLE_TAGS.finditer(body):
        if tag[1] == b"":
            tables += 1
        elif tag[1] == b"/" and tables:
            tables -= 1
    return tables > 0


def _check_heads(heading: tuple[Element, re.Match[str]] | None, heads: int) -> None:
    """Refuse a stating *heading* that *heads* no record before the next one, or the page's end."""
    if heading is not None and not heads:
        msg = f"the headings {[cell_text(heading[0])]!r} head no record"
        raise ReadError(msg)


# Each is shown, by help() and a repr, and pickled as the public module's that exports it.
_exported("flatread.extend", cell_text, table_cells, table_header)
