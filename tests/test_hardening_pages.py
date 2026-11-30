"""The page reads, Pdf, Html and HtmlRecords, against bodies built to misread or exhaust them.

The parses beneath them are tested directly: ``flatread._html`` (a page parsed leniently, its encoding read strictly,
its cells' text as the page renders it, its table's rows), ``flatread._xml``'s strict parse, and ``flatread._pdf``'s
text layer and the caps a read spends. What a reader refuses, or reads, is tested through ``fr.Html``,
``fr.HtmlRecords`` and ``fr.Pdf`` and its ``fr.Layout``.
"""

import codecs
import datetime as dt
import re
import time
import zlib
from typing import TYPE_CHECKING, Annotated

import msgspec
import polars as pl
import pytest
from lxml import etree
from pdfminer import pdftypes

import flatread as fr
import flatread._pdf
from flatread import extend as fx
from flatread._html import anchor, cell_text, cells, href, parse_html, rows, table_header
from flatread._pdf import text_layer
from flatread._xml import parse_xml
from flatread.errors import EmptyBodyError, RaggedRowError, ReadError
from tests.support import html
from tests.support.pdf import document, pdf

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from flatread._html import Element

# libxml2 2.14 rewrote its HTML tokenizer; lxml's Windows wheels still bundle 2.11, which keeps a CDATA section's text
# and nests one level deeper before its limit. These cases state 2.14's parse.
_LIBXML_BEFORE_2_14 = pytest.mark.xfail(
    etree.LIBXML_VERSION < (2, 14), reason="libxml2 before 2.14 parses this HTML otherwise", strict=True
)


# -- The HTML parse: a page parsed leniently, its cells' text read as the page renders it ------------------------------


class TestParseHtml:
    @pytest.mark.parametrize(
        ("label", "markup", "expected_text"),
        [
            ("full page", "<html><body><p>x</p></body></html>", "x"),
            ("table fragment", "<table><tr><td>x</td></tr></table>", "x"),
            ("anchor fragment", '<a href="/ptr/uuid/">Doe, Jane</a>', "Doe, Jane"),
            ("bare text", "Doe, Jane", "Doe, Jane"),
            ("bytes input", b"<table><tr><td>x</td></tr></table>", "x"),
        ],
    )
    def test_parses_every_input_shape(self, label: str, markup: str | bytes, expected_text: str) -> None:
        """Every shape parses and keeps its text. Scrapling roots each one at ``<html>`` (lxml rooted a fragment at
        its own tag), so a caller selects with ``css`` and the root tag is the same for all of them.
        """
        el = parse_html(markup)
        assert el is not None, label
        assert el.tag == "html", label
        assert cell_text(el) == expected_text, label

    @pytest.mark.parametrize(
        "markup",
        [
            "",
            "   ",
            "\n\t ",
            # Bodies with markup but no element: the lxml parse returned None for each, and Scrapling builds a
            # Selector with no root for each, which raises on ``.tag`` / ``.css`` — so ``parse_html`` must say None.
            "<!DOCTYPE html>",
            "<!-- x -->",
            "<?xml version='1.0'?>",
            "<![CDATA[x]]>",
            "</td>",
        ],
    )
    def test_empty_body_is_none(self, markup: str) -> None:
        """A body with nothing to parse — blank, or markup that holds no element — is ``None``, never a broken
        ``Selector`` (Scrapling leaves the root unset for the latter, and every later call on it raises).
        """
        assert parse_html(markup) is None

    def test_recovers_from_broken_markup(self) -> None:
        """Unclosed tags and unquoted attributes must not lose the data."""
        el = parse_html("<table><tr><td>AAPL<td>1.23<tr><td>MSFT<td>4.56</table>")
        assert el is not None
        table = el.css("table").first
        assert table is not None
        assert [[cell_text(c) for c in cells(r)] for r in rows(table)] == [
            ["AAPL", "1.23"],
            ["MSFT", "4.56"],
        ]

    def test_a_nul_byte_is_deleted(self) -> None:
        """A KNOWN difference from the lxml engine: Scrapling deletes NUL bytes before parsing, where lxml
        turned each into U+FFFD. No scraped page has carried one; pinned so the change is a decision, not a surprise.
        """
        for markup in ("<td>a\x00b</td>", b"<td>a\x00b</td>"):
            el = parse_html(markup)
            assert el is not None
            assert cell_text(el) == "ab"


class TestCellText:
    """``cell_text`` reads a cell's text as the page renders it.

    Its runs as written, a ``<br>`` a space, each run of whitespace one space and the ends stripped: a cell of text
    that markup splits (``Salt <b>Lake</b> City``) reads as one, where bs4's ``get_text(strip=True)`` joined its runs
    stripped (``SaltLakeCity``).
    """

    @pytest.mark.parametrize(
        ("markup", "expected"),
        [
            ("<td>AAPL</td>", "AAPL"),
            ("<td>  AAPL  </td>", "AAPL"),
            # Inline children: the runs as written, their spaces kept.
            ("<td>A <b>B</b></td>", "A B"),
            ("<td>A <b>B</b> C</td>", "A B C"),
            ("<td>Salt <b>Lake</b> City</td>", "Salt Lake City"),
            ("<td><span>1,234</span><span>.56</span></td>", "1,234.56"),
            ("<td>line1<br/>line2</td>", "line1 line2"),
            ("<td>New<br>York</td>", "New York"),
            ("<td>x<!-- comment -->y</td>", "xy"),
            ("<td></td>", ""),
            ("<td>   </td>", ""),
            ("<td>\n  Hon. Mark\n  Alford\n</td>", "Hon. Mark Alford"),
            ("<td><a href='#'> Doe , Jane </a></td>", "Doe , Jane"),
            ("<td>a<div>b</div>c</td>", "abc"),
            # Adversarial extras: script text is cell text, &nbsp; stays U+00A0 inside the text and is stripped at
            # its ends, and a blank run between elements is one space.
            ("<td>x<script>var q=1</script>y</td>", "xvar q=1y"),
            ("<td>A&nbsp;B</td>", "A\xa0B"),
            ("<td>&nbsp;</td>", ""),
            ("<td><b>A</b> <b>B</b></td>", "A B"),
            # A comment's text is no cell's, and the runs around it read as written. libxml2 2.14 drops a CDATA
            # section, where 2.11 (lxml's Windows wheels) keeps its text.
            ("<td>12<!-- c --> 34</td>", "12 34"),
            pytest.param("<td>12<![CDATA[x]]> 34</td>", "12 34", marks=_LIBXML_BEFORE_2_14),
        ],
    )
    def test_reads_the_text_a_page_renders(self, markup: str, expected: str) -> None:
        el = parse_html(markup)
        assert el is not None
        assert cell_text(el) == expected

    def test_is_not_scraplings_default_get_all_text(self) -> None:
        r"""Guard the trap: Scrapling's default ``get_all_text`` skips ``<script>``/``<style>`` and joins with ``\\n``.

        Using it would turn ``x<script>var q=1</script>y`` into ``"x\\ny"`` where the cell's text, its script's
        included, is ``"xvar q=1y"``.
        """
        el = parse_html("<td>x<script>var q=1</script>y</td>")
        assert el is not None
        assert str(el.get_all_text(strip=True)) == "x\ny"  # the WRONG answer
        assert cell_text(el) == "xvar q=1y"  # the cell's text


class TestCells:
    def test_mixed_th_td_in_document_order(self) -> None:
        """``cells`` must preserve document order — header/row zips depend on it."""
        el = parse_html("<tr><th>A</th><td>B</td><th>C</th><td>D</td></tr>")
        assert el is not None
        assert [cell_text(c) for c in cells(el)] == ["A", "B", "C", "D"]

    def test_is_recursive_like_bs4_find_all(self) -> None:
        """bs4's ``find_all(['td','th'])`` is recursive; a nested table's cells
        are included. The port must not silently switch to direct children.
        """
        el = parse_html("<tr><td>outer<table><tr><td>inner</td></tr></table></td></tr>")
        assert el is not None
        assert [cell_text(c) for c in cells(el)] == ["outerinner", "inner"]


class TestCellTextTailHandling:
    """A cell's own tail text must never leak into its value.

    ``<td>a</td>  TAILTEXT  <td>…`` — the text after a cell's closing tag belongs to its parent row, not to the
    cell, so this markup reads exactly ``["a", "bc"]``.
    """

    _MARKUP = "<tr><td>a</td>  TAILTEXT  <td>b<i>c</i></td> MORE </tr>"

    def test_tail_excluded(self) -> None:
        el = parse_html(self._MARKUP)
        assert el is not None
        assert [cell_text(t) for t in cells(el)] == ["a", "bc"]

    def test_plain_and_wrapped_cells_agree(self) -> None:
        """A childless cell and the same content wrapped in a span read the same."""
        plain = parse_html("<td>  1,234.5  </td>")
        wrapped = parse_html("<td><span>  1,234.5  </span></td>")
        assert plain is not None
        assert wrapped is not None
        assert cell_text(plain) == cell_text(wrapped) == "1,234.5"


class TestTableHeader:
    """``table_header`` reads a table's first row and never judges it; ``rows`` refuses a table holding another."""

    @staticmethod
    def _first_table(markup: str) -> Element:
        doc = parse_html(markup)
        assert doc is not None
        table = doc.css("table").first
        assert table is not None
        return table

    def test_header_reads_a_repeated_name_without_raising(self) -> None:
        # Reading never judges: a format must be able to look at a table's header and walk away from the table.
        assert table_header(self._first_table("<table><tr><th>A</th><th>A</th></tr></table>")) == ["A", "A"]

    def test_header_reads_a_table_holding_another_without_raising(self) -> None:
        table = self._first_table(
            "<table><tr><th>A</th></tr><tr><td><table><tr><td>x</td></tr></table></td></tr></table>"
        )
        assert table_header(table) == ["A"]
        with pytest.raises(ReadError, match=r"holds another table$"):
            rows(table)

    def test_header_of_a_table_without_rows_is_none(self) -> None:
        assert table_header(self._first_table("<table></table>")) is None


def test_a_link_is_its_own_anchor() -> None:
    doc = parse_html(b'<p><a href="/x">X</a></p>')
    assert doc is not None
    (link,) = doc.css("a")
    assert anchor(link) is link
    assert href(link) == "/x"
    assert type(href(link)) is str


class TestBytesInputHonorsTheDeclaredCharset:
    """Why the page decoders read BYTES rather than ``Response.text``.

    ``Response.text`` decodes using the charset from the **HTTP header**, falling back to UTF-8. A page that declares
    its encoding only in a ``<meta>`` tag therefore mojibakes silently — httpx never looks at the markup. lxml does,
    so passing it the raw bytes is strictly more faithful.

    Measured 2026-08-11: every page read sends ``charset=utf-8`` on the header, so this is **not** a
    live bug — it is the failure mode reading bytes makes unreachable, and this test is what keeps it unreachable
    if someone "simplifies" a decoder back to reading ``str``.
    """

    _MARKUP = '<html><head><meta charset="windows-1252"></head><body><td>Café — 90%</td></body></html>'

    def test_bytes_input_uses_the_meta_charset(self) -> None:
        doc = parse_html(self._MARKUP.encode("cp1252"))
        assert doc is not None
        assert cell_text(cells(doc)[0]) == "Café — 90%"

    def test_pre_decoded_text_is_what_would_have_been_corrupted(self) -> None:
        """The negative control — what ``Response.text`` would have produced for the same page.

        Not a complaint about httpx: with no charset on the header its documented fallback is UTF-8, and decoding
        cp1252 bytes as UTF-8 with ``errors="replace"`` is lossy by construction. The point is that the loss happens
        BEFORE the parser sees the markup, so no amount of care downstream can recover it.
        """
        as_text = self._MARKUP.encode("cp1252").decode("utf-8", errors="replace")
        doc = parse_html(as_text)
        assert doc is not None
        assert cell_text(cells(doc)[0]) != "Café — 90%"
        assert "�" in cell_text(cells(doc)[0])


class TestBytesThatDeclareNoCharsetAreUtf8:
    """A ``bytes`` page with no BOM and no ``<meta>`` charset in its head is UTF-8, read strictly.

    Until 2026-11-06 libxml2 fell back to Latin-1 for one, so ``café`` read as ``cafÃ©``, with no error.
    """

    _CELL = "café — x"

    @pytest.mark.parametrize(
        "markup",
        [
            f"<table><tr><td>{_CELL}</td></tr></table>",
            f"<html><head><title>t</title></head><body><td>{_CELL}</td></body></html>",
        ],
        ids=["fragment", "page"],
    )
    def test_undeclared_utf8_reads_as_written(self, markup: str) -> None:
        doc = parse_html(markup.encode())
        assert doc is not None
        assert cell_text(cells(doc)[0]) == self._CELL

    def test_undeclared_bytes_that_are_not_utf8_raise(self) -> None:
        with pytest.raises(ReadError, match=r"^the page declares no charset and byte 7 is not UTF-8$"):
            parse_html(f"<td>{self._CELL}</td>".encode("cp1252"))

    def test_a_charset_declared_past_the_first_1024_bytes_is_honored(self) -> None:
        """libxml2 reads a ``<meta charset>`` after a long ``<style>``, past the WHATWG prescan's window."""
        head = f"<head><title>t</title><style>/*{'x' * 2000}*/</style><meta charset='windows-1252'></head>"
        doc = parse_html(f"<html>{head}<body><td>{self._CELL}</td></body></html>".encode("cp1252"))
        assert doc is not None
        assert cell_text(cells(doc)[0]) == self._CELL

    def test_a_charset_declared_in_http_equiv_form_is_honored(self) -> None:
        head = '<meta http-equiv="Content-Type" content="text/html; charset=windows-1252">'
        doc = parse_html(f"{head}<td>{self._CELL}</td>".encode("cp1252"))
        assert doc is not None
        assert cell_text(cells(doc)[0]) == self._CELL

    @pytest.mark.parametrize(
        "body",
        [
            "<html><head><title>t</title></head><body><p>set charset=windows-1252 in the header</p><td>{}</td></body>",
            "<td>{}</td><p>an article on charset= headers</p>",
        ],
        ids=["in the body", "in text of a page with no head"],
    )
    def test_text_that_mentions_charset_declares_nothing(self, body: str) -> None:
        """Until a review caught it, any ``charset=`` in the bytes turned the UTF-8 default off, so an article saying
        it let libxml2 read UTF-8 text as Latin-1 again.
        """
        doc = parse_html(body.format(self._CELL).encode())
        assert doc is not None
        assert cell_text(cells(doc)[0]) == self._CELL

    def test_a_meta_tag_in_the_body_declares_nothing(self) -> None:
        markup = f"<html><head></head><body><meta charset='windows-1252'><td>{self._CELL}</td></body></html>"
        with pytest.raises(ReadError, match=r"^the page declares no charset and byte \d+ is not UTF-8$"):
            parse_html(markup.encode("cp1252"))

    def test_a_byte_order_mark_is_a_declaration(self) -> None:
        doc = parse_html(codecs.BOM_UTF8 + f"<td>{self._CELL}</td>".encode())
        assert doc is not None
        assert cell_text(cells(doc)[0]) == self._CELL


class TestADeclaredCharset:
    """Until 2026-11-14 a byte that is not the declared charset read as U+FFFD: ``café`` as ``caf�``."""

    def test_a_byte_that_is_not_the_declared_charset_raises(self) -> None:
        body = b'<html><head><meta charset="utf-8"></head><body><td>caf\xe9</td></body></html>'
        with pytest.raises(ReadError, match=r"^the page declares the charset 'utf-8' and byte 54 is not utf-8$"):
            parse_html(body)

    def test_the_http_equiv_form_and_a_byte_order_mark_are_checked_too(self) -> None:
        head = b'<meta http-equiv="Content-Type" content="text/html; charset=shift_jis">'
        with pytest.raises(ReadError, match=r"^the page declares the charset 'shift_jis' and byte \d+ is not"):
            parse_html(head + b"<td>\x81</td>")
        with pytest.raises(ReadError, match=r"^the page declares the charset 'utf-8-sig' and byte 7 is not"):
            parse_html(codecs.BOM_UTF8 + b"<td>caf\xe9</td>")

    @pytest.mark.parametrize("charset", ["klingon", "base64", ""])
    def test_a_charset_python_does_not_read_raises(self, charset: str) -> None:
        body = f'<head><meta charset="{charset}"></head><td>x</td>'.encode()
        with pytest.raises(ReadError, match=rf"^the page declares the charset '{charset}', which is no charset Python"):
            parse_html(body)

    def test_a_page_in_its_declared_charset_reads(self) -> None:
        doc = parse_html('<head><meta charset="windows-1252"></head><td>café</td>'.encode("cp1252"))
        assert doc is not None
        assert cell_text(doc.css("td")[0]) == "café"

    def test_finding_the_declaration_is_linear(self) -> None:
        # Until 2026-11-14 ``<meta\b[^>]*`` rescanned every later ``<meta``: 240 KB of them took 26 s.
        started = time.perf_counter()
        parse_html(b"<meta " * 40_000 + b"</head><td>x</td>")
        assert time.perf_counter() - started < 2


class TestDepthLimit:
    """libxml2's 256-level nesting limit stays on (``huge_tree`` off), as it has always been here.

    Measured 2026-10-05: of 300 nested ``<div>``s both the lxml parse and Scrapling with ``huge_tree=False`` keep 254
    (256 less ``<html>`` and ``<body>``), and the innermost text is cut; with ``huge_tree=True`` all 300 survive. The
    200-deep control shows the limit, not a broken parse, is what removes the text.
    """

    @_LIBXML_BEFORE_2_14
    def test_text_past_the_limit_is_cut(self) -> None:
        doc = parse_html("<html><body>" + "<div>" * 300 + "deep" + "</div>" * 300 + "</body></html>")
        assert doc is not None
        assert len(doc.css("div")) == 254  # 256 levels less <html> and <body>
        assert "deep" not in cell_text(doc)

    def test_text_within_the_limit_is_kept(self) -> None:
        doc = parse_html("<html><body>" + "<div>" * 200 + "deep" + "</div>" * 200 + "</body></html>")
        assert doc is not None
        assert cell_text(doc) == "deep"


# -- Html and HtmlRecords: pages built to misread a reader, refused ----------------------------------------------------


class _Quote(msgspec.Struct, frozen=True, gc=False):
    name: Annotated[str, fr.Label("Name")]
    rate: Annotated[float | None, fr.Label("Rate")]


_QUOTES = fr.Reader(_Quote, fr.Html())


def _table(*trs: str, head: str = "<tr><th>Name</th><th>Rate</th></tr>") -> bytes:
    return f"<table>{head}{''.join(trs)}</table>".encode()


class TestATypedCellIsOneTextRun:
    """Until 2026-11-14 a cell's runs were joined: ``5.3<sup>1</sup>`` read 5.31 and ``1<br>25`` 125, with no error."""

    @pytest.mark.parametrize(
        ("cell", "runs"),
        [
            ("5.3<sup>1</sup>", ["5.3", "1"]),
            ("1<br>25", ["1", "25"]),
            ('<span style="display:none">9</span>5', ["9", "5"]),
            ("12<!-- c -->34", ["12", "34"]),
        ],
        ids=["footnote", "line break", "hidden span", "comment"],
    )
    def test_a_number_cell_of_two_runs_raises(self, cell: str, runs: list[str]) -> None:
        with pytest.raises(ReadError, match=rf"^row 1: its 'Rate' cell holds the text runs {re.escape(repr(runs))}"):
            _QUOTES.rows(_table(f"<tr><td>A</td><td>{cell}</td></tr>"))

    def test_a_date_or_a_flag_of_two_runs_raises(self) -> None:
        class Day(msgspec.Struct, frozen=True, gc=False):
            day: Annotated[dt.date, fr.Label("Day"), fr.Format("%m/%d/%Y")]
            held: Annotated[bool, fr.Label("Held"), fr.Flag("Y", "N")]

        days = fr.Reader(Day, fr.Html())
        head = "<tr><th>Day</th><th>Held</th></tr>"
        with pytest.raises(ReadError, match=r"^row 1: its 'Day' cell holds the text runs \['01/02', '/2026'\]"):
            days.rows(_table("<tr><td>01/02<br>/2026</td><td>Y</td></tr>", head=head))
        with pytest.raises(ReadError, match=r"^row 1: its 'Held' cell holds the text runs \['Y', '\*'\]"):
            days.rows(_table("<tr><td>01/02/2026</td><td>Y<sup>*</sup></td></tr>", head=head))

    def test_one_run_in_markup_and_a_text_cell_of_many_read(self) -> None:
        body = _table("<tr><td>A <b>Muni</b></td><td> <b>4.5</b> </td></tr>")
        assert _QUOTES.rows(body) == [_Quote("A Muni", 4.5)]

    def test_a_records_number_of_two_runs_raises(self) -> None:
        class Count(msgspec.Struct, frozen=True, gc=False):
            n: Annotated[int, fr.Label(".n")]

        with pytest.raises(ReadError, match=r"^record 1: its '\.n' cell holds the text runs \['1', '2'\], not one$"):
            fr.Reader(Count, fr.HtmlRecords(record="div.c")).rows(
                b'<div class="c"><p class="n">1<sup>2</sup></p></div>'
            )


class TestACutPage:
    """A page is cut where a ``<table>`` has no ``</table>`` after it, outside comments, in any case."""

    def test_a_stray_end_tag_closes_no_later_table(self) -> None:
        body = b"</table>" + _table("<tr><td>a</td><td>4</td></tr>")[: -len(b"</table>")]
        with pytest.raises(ReadError, match=r"^the page was cut"):
            _QUOTES.rows(body)

    def test_a_table_in_a_comment_and_an_end_tag_in_any_case_are_read_as_written(self) -> None:
        body = b"<!-- <table> -->" + _table("<tr><td>a</td><td>4</td></tr>").replace(b"</table>", b"</TABLE >")
        assert _QUOTES.rows(body) == [_Quote("a", 4.0)]


class TestRowsAndTheirNumbers:
    """Every error names a row as the typing does: among the rows with cells, from 1 under the header."""

    def test_an_empty_tr_numbers_no_row_in_either_error(self) -> None:
        empty = "<tr></tr>"
        with pytest.raises(ReadError, match=r"^the 'Rate' cell 'x' is not a number: row 2$"):
            _QUOTES.rows(_table(empty, "<tr><td>a</td><td>1</td></tr>", "<tr><td>b</td><td>x</td></tr>"))
        with pytest.raises(RaggedRowError, match=r"^row 2 of the table under header"):
            _QUOTES.rows(_table(empty, "<tr><td>a</td><td>1</td></tr>", "<tr><td>b</td></tr>"))
        with pytest.raises(ReadError, match=r"^row 2: its 'Rate' cell holds the text runs"):
            _QUOTES.rows(_table(empty, "<tr><td>a</td><td>1</td></tr>", "<tr><td>b</td><td>1<br>2</td></tr>"))


class TestNoQuadraticWalk:
    """Until 2026-11-14 8000 headings took 16 s (an XPath per heading), a 20k-cell header 3.8 s (a count per cell)."""

    class Rec(msgspec.Struct, frozen=True, gc=False):
        year: int
        a: Annotated[str, fr.Label("")]

    def test_headings_are_found_in_one_walk(self) -> None:
        reader = fr.Reader(
            self.Rec, fr.HtmlRecords(record="p", heading="h2", heading_pattern=re.compile(r"(?P<year>\d+)"))
        )
        started = time.perf_counter()
        read = reader.rows(b"".join(b"<h2>%d</h2><p>x</p>" % n for n in range(8000)))
        assert time.perf_counter() - started < 2
        assert (read[0], read[-1]) == (self.Rec(0, "x"), self.Rec(7999, "x"))

    def test_a_record_inside_its_heading_is_the_previous_headings(self) -> None:
        reader = fr.Reader(
            self.Rec, fr.HtmlRecords(record="p", heading="div.h", heading_pattern=re.compile(r"(?P<year>\d+)\w*"))
        )
        body = b'<div class="h">1</div><p>x</p><div class="h">2<p>y</p></div><p>z</p>'
        assert reader.rows(body) == [self.Rec(1, "x"), self.Rec(1, "y"), self.Rec(2, "z")]

    def test_a_wide_header_is_counted_once(self) -> None:
        class One(msgspec.Struct, frozen=True, gc=False):
            a: Annotated[str, fr.Label("a")]

        n = 20_000
        reader = fr.Reader(One, fr.Html())
        started = time.perf_counter()
        with pytest.raises(ReadError, match=r"names \['a'\] more than once$"):
            reader.rows(b"<table><tr>" + b"<th>a</th>" * n + b"</tr><tr>" + b"<td>1</td>" * n + b"</tr></table>")
        assert time.perf_counter() - started < 2


class TestATablesRows:
    """A table's header and rows as Html reads them, and the shapes it refuses rather than misread."""

    class Pair(msgspec.Struct, frozen=True, gc=False):
        a: Annotated[str, fr.Label("A")]
        b: Annotated[str, fr.Label("B")]

    class One(msgspec.Struct, frozen=True, gc=False):
        a: Annotated[str, fr.Label("A")]

    def test_cells_are_verbatim(self) -> None:
        # A text cell is kept as written: a missing token is the reader's to read (null_values), not the page's.
        body = b"<table><tr><th>A</th></tr><tr><td>-</td></tr></table>"
        assert fr.Reader(self.One, fr.Html()).rows(body) == [self.One("-")]

    def test_unclosed_cells_do_not_nest(self) -> None:
        # Farside hand-writes unclosed <td>/<tr>. lxml closes them implicitly; bs4's html.parser did not, which made
        # every cell slurp the rest of the table.
        class Flow(msgspec.Struct, frozen=True, gc=False):
            day: Annotated[str, fr.Label("Date")]
            ibit: Annotated[str, fr.Label("IBIT")]

        body = b"<table><tr><th>Date<th>IBIT<tr><td>05 Jan 2026<td>7.7</table>"
        assert fr.Reader(Flow, fr.Html()).rows(body) == [Flow("05 Jan 2026", "7.7")]

    def test_a_row_longer_than_the_header_raises(self) -> None:
        # Until 2026-10-05 zip(strict=False) dropped the third cell without a word.
        with pytest.raises(
            RaggedRowError, match=r"^row 1 of the table under header \['A', 'B'\] has 3 cells: \['1', '2', '3'\]$"
        ):
            fr.Reader(self.Pair, fr.Html()).rows(
                b"<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td><td>3</td></tr></table>"
            )

    def test_a_repeated_column_name_raises_with_no_data_rows(self) -> None:
        with pytest.raises(ReadError, match=r"names \['A'\] more than once$"):
            fr.Reader(self.One, fr.Html()).rows(b"<table><tr><th>A</th><th>A</th></tr></table>")

    def test_a_table_inside_a_cell_raises(self) -> None:
        # Until 2026-11-06 the inner table's rows read as the outer one's. A format that finds the outer table alone
        # meets the refusal; one that finds every table reads two.
        body = (
            b'<table class="outer"><tr><th>A</th><th>B</th></tr>'
            b"<tr><td>1</td><td><table><tr><td>2</td><td>3</td></tr></table></td></tr></table>"
        )
        with pytest.raises(ReadError, match=r"^the table under header \['A', 'B'\] holds another table$"):
            fr.Reader(self.Pair, fr.Html(selector="table.outer")).rows(body)


class _Holding(msgspec.Struct, frozen=True, gc=False):
    number: Annotated[int, fr.Label("#")]
    day: Annotated[dt.date, fr.Label("Date"), fr.Format("%m/%d/%Y")]
    name: Annotated[str, fr.Label("Asset Name")]
    rate: Annotated[float | None, fr.Label("Rate")]
    held: Annotated[bool, fr.Label("Held"), fr.Flag("Y", "N")]


_HOLDINGS = fr.Reader(_Holding, fr.Html())


def _holdings(*found: tuple[str, ...], header: tuple[str, ...] = html.HEADER) -> bytes:
    """Return a page of one table, its *header* in a ``<thead>`` and the rows *found* in its ``<tbody>``."""

    def tr(values: tuple[str, ...], tag: str) -> str:
        return "<tr>" + "".join(f"<{tag}>{value}</{tag}>" for value in values) + "</tr>"

    table = f"<table><thead>{tr(header, 'th')}</thead><tbody>{''.join(tr(row, 'td') for row in found)}</tbody></table>"
    return f"<html><body><p>Holdings</p>{table}</body></html>".encode()


class TestAnHtmlTable:
    """A page's one table as Html reads it: its header the struct's labels, each cell's text typed by its field."""

    def test_a_clean_table_reads_typed(self) -> None:
        body = _holdings(html.ROW, (" 2 ", "\n 04/25/2025 ", "A <b>Muni</b>\n<div>Bond</div>", "  ", "N"))
        assert _HOLDINGS.rows(body) == [
            _Holding(1, dt.date(2025, 4, 24), "Acme", 4.5, held=True),
            _Holding(2, dt.date(2025, 4, 25), "A Muni Bond", None, held=False),
        ]
        assert _HOLDINGS.frame(body).schema == pl.Schema(
            {"number": pl.Int64, "day": pl.Date, "name": pl.String, "rate": pl.Float64, "held": pl.Boolean}
        )

    @pytest.mark.parametrize(
        ("cell", "message"),
        [
            ({0: "1.5"}, r"^the '#' cell '1.5' is not a whole number: row 2$"),
            ({1: "4/24/2025"}, r"^the 'Date' cell '4/24/2025' is not a date written %m/%d/%Y: row 2$"),
            ({3: "high"}, r"^the 'Rate' cell 'high' is not a number: row 2$"),
            ({4: "yes"}, r"^the 'Held' cell 'yes' is not 'Y' or 'N': row 2$"),
            ({2: " "}, r"^the \['Asset Name'\] columns have an empty cell, a short row or no column, .*: row 2$"),
        ],
        ids=["fraction", "unpadded date", "text in float", "another flag", "a blank required cell"],
    )
    def test_a_cell_not_its_fields_type_raises_naming_its_row(self, cell: dict[int, str], message: str) -> None:
        wrong = tuple(cell.get(i, value) for i, value in enumerate(html.ROW))
        with pytest.raises(ReadError, match=message):
            _HOLDINGS.rows(_holdings(html.ROW, wrong))

    def test_a_wide_table_reads_long(self) -> None:
        class Rate(msgspec.Struct, frozen=True, gc=False):
            day: Annotated[dt.date, fr.Label("Date"), fr.Format("%m/%d/%Y")]
            fund: str
            rate: float | None

        reader = fr.Reader(Rate, fr.Html(unread_cells="value"), shape=fr.Long(keys=re.compile(r"[A-Z]+")))
        body = _holdings(("04/24/2025", "4.5", ""), header=("Date", "IBIT", "GBTC"))
        assert reader.rows(body) == [Rate(dt.date(2025, 4, 24), "IBIT", 4.5), Rate(dt.date(2025, 4, 24), "GBTC", None)]
        with pytest.raises(ReadError, match=r"^the header's columns \['ibit'\] are not keys"):
            reader.rows(_holdings(("04/24/2025", "4.5"), header=("Date", "ibit")))


class _File(msgspec.Struct, frozen=True, gc=False):
    title: Annotated[str, fr.Label("File")]
    path: Annotated[str, fr.Label("File"), fr.Link()]
    size: Annotated[int, fr.Label("Size")]


def test_a_cell_reads_its_text_and_its_link() -> None:
    body = (
        b"<table><tr><th>File</th><th>Size</th></tr>"
        b'<tr><td><a href="/a.zip">A <b>file</b></a></td><td>7</td></tr></table>'
    )
    files = fr.Reader(_File, fr.Html())
    assert files.rows(body) == [_File("A file", "/a.zip", 7)]
    assert files.frame(body).columns == ["title", "path", "size"]


class _Shares(msgspec.Struct, frozen=True, gc=False):
    long: Annotated[int, fr.Label("LONG")]
    long_pct: Annotated[float, fr.Label("%")]
    short: Annotated[int, fr.Label("SHORT")]
    short_pct: Annotated[float, fr.Label("%")]


def test_a_label_written_more_often_than_its_fields_raises() -> None:
    body = b"<table><tr><th>LONG</th><th>%</th><th>SHORT</th><th>%</th><th>%</th></tr></table>"
    with pytest.raises(ReadError, match=r"names \['%'\] more than once$"):
        fr.Reader(_Shares, fr.Html()).rows(body)


# -- The XML parse: strict and hardened --------------------------------------------------------------------------------


class TestParseXml:
    """The strict, hardened XML parse every XML decoder shares."""

    def test_a_document_reads_to_its_root(self) -> None:
        root = parse_xml(b'<?xml version="1.0" encoding="utf-8"?><a xmlns="urn:x"><b>1</b></a>')
        assert root.tag == "{urn:x}a"
        assert [child.text for child in root] == ["1"]

    @pytest.mark.parametrize("body", [b"", b" \r\n\t"])
    def test_an_empty_body_is_an_empty_body(self, body: bytes) -> None:
        with pytest.raises(EmptyBodyError, match=r"^the body is empty$"):
            parse_xml(body)

    @pytest.mark.parametrize(
        "body",
        [b"not xml", b"<a><b>1</b>", b"<a></b>", b'{"a": 1}', b"<a/><b/>"],
        ids=["text", "cut off", "mismatched", "json", "two roots"],
    )
    def test_a_body_that_is_not_one_well_formed_document_raises(self, body: bytes) -> None:
        """No recovery: a cut-off body raises rather than reading as the elements before the cut."""
        with pytest.raises(ReadError, match=r"^the body is not well-formed XML: "):
            parse_xml(body)

    def test_an_internal_entity_is_not_expanded(self) -> None:
        """The billion-laughs guard: lxml would expand a declared entity into the text by default."""
        root = parse_xml(b'<!DOCTYPE a [ <!ENTITY lol "EXPANDED"> ]><a>&lol;</a>')
        assert "EXPANDED" not in etree.tostring(root).decode()

    def test_an_external_entity_is_not_fetched(self, tmp_path: Path) -> None:
        secret = tmp_path / "secret.txt"
        secret.write_text("SECRET")
        body = f'<!DOCTYPE a [ <!ENTITY x SYSTEM "{secret.as_uri()}"> ]><a>&x;</a>'.encode()
        assert "SECRET" not in etree.tostring(parse_xml(body)).decode()


# -- The PDF text layer: each page's lines as drawn, and the caps a read spends ----------------------------------------


_FONT = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
_TEXT = b"BT /F1 11 Tf 72 720 Td (a) Tj ET"


def _page(content: bytes, *forms: bytes, flate: bool = False) -> bytes:
    """Return a one-page PDF drawing *content*, with *forms* as objects 6 on, each ``/X`` the next."""
    stream = zlib.compress(content) if flate else content
    filtered = b" /Filter /FlateDecode" if flate else b""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>",
        _FONT,
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> /XObject << /X 6 0 R >> >> /Contents 5 0 R >>"
        ),
        b"<< /Length %d%b >>\nstream\n%b\nendstream" % (len(stream), filtered, stream),
    ]
    for n, form in enumerate(forms, start=6):
        drawn = b" /XObject << /X %d 0 R >>" % (n + 1) if n + 1 < 6 + len(forms) else b""
        objects.append(
            b"<< /Type /XObject /Subtype /Form /BBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >>%b >> "
            b"/Length %d >>\nstream\n%b\nendstream" % (drawn, len(form), form)
        )
    return document(objects)


def _drawn(times: int, by: str) -> bytes:
    """Return a PDF drawing one deflated 300 kB stream *times*: by as many pages, in a page's contents, or as a form."""
    stream = zlib.compress(_TEXT + b" " * (300 << 10))
    form = b" /Type /XObject /Subtype /Form /BBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >>"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",
        _FONT,
        b"<< /Length %d /Filter /FlateDecode%b >>\nstream\n%b\nendstream" % (len(stream), form, stream),
        b"<< /Length %d >>\nstream\n%b\nendstream" % (6 * times, b"/X Do " * times),
    ]
    contents = {"pages": b"4 0 R", "contents": b"[%b]" % b" ".join([b"4 0 R"] * times), "form": b"5 0 R"}[by]
    pages = range(6, 6 + (times if by == "pages" else 1))
    objects.extend(
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 3 0 R >> /XObject << /X 4 0 R >> >> /Contents %b >>" % contents
        for _ in pages
    )
    objects[1] = b"<< /Type /Pages /Kids [%b] /Count %d >>" % (b" ".join(b"%d 0 R" % n for n in pages), len(pages))
    return document(objects)


def test_the_lines_are_each_page_s_in_drawn_order_with_their_positions() -> None:
    lines = text_layer(pdf(["one", "two  words"], ["three"]))
    assert [(line.page, line.text) for line in lines] == [(0, "one"), (0, "two  words"), (1, "three")]
    assert lines[0].top > lines[1].top
    assert lines[1].words == "two words"
    xs = [x for x, _ in lines[1].chars]
    assert xs[0] == pytest.approx(72.0)
    assert xs == sorted(xs)


def test_a_figure_s_characters_are_read_where_the_page_draws_it_a_rule_skipped() -> None:
    form = b"BT /F1 11 Tf 72 700 Td (inside) Tj ET"
    page = b"BT /F1 11 Tf 72 720 Td (outside) Tj ET 72 690 m 300 690 l S /Fx Do"
    body = document(
        [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            (
                b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                b"/Resources << /Font << /F1 3 0 R >> /XObject << /Fx 6 0 R >> >> /Contents 5 0 R >>"
            ),
            b"<< /Length %d >>\nstream\n%b\nendstream" % (len(page), page),
            (
                b"<< /Type /XObject /Subtype /Form /BBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> "
                b"/Length %d >>\nstream\n%b\nendstream" % (len(form), form)
            ),
        ]
    )
    assert [line.text for line in text_layer(body)] == ["outside", "inside"]


@pytest.mark.parametrize("body", [b"", b" \n\t "], ids=["empty", "whitespace"])
def test_an_empty_body_or_one_of_whitespace_is_an_empty_body(body: bytes) -> None:
    with pytest.raises(EmptyBodyError, match=r"^the body is empty$"):
        text_layer(body)


def test_a_space_the_grouper_inserts_between_words_sits_at_the_character_before_it() -> None:
    (line,) = text_layer(pdf([(72, 700, "ab"), (93, 700, "cd")]))
    assert line.text == "ab cd"
    assert line.chars[2][0] == line.chars[1][0]


_DECODED_PAST = re.escape(
    "the PDF's streams decode to more than 1048576 bytes, a page's or a form's each time it is drawn"
)


class TestAPdfsCaps:
    """Until 2026-11-14 a 4 KB chain of forms took 8 s and 353 MB, and a 102 KB Flate stream inflated to 100 MB."""

    def test_forms_nested_past_the_cap_raise(self) -> None:
        body = _page(b"/X Do", *[b"/X Do"] * 17, _TEXT)
        with pytest.raises(ReadError, match=r"^the PDF nests forms \(XObjects\) more than 16 deep$"):
            text_layer(body)

    def test_forms_drawn_past_the_cap_raise(self) -> None:
        body = _page(b"/X Do", *[b"/X Do /X Do"] * 14, _TEXT)  # 2**14 draws of the last form, 12 deep
        started = time.perf_counter()
        with pytest.raises(ReadError, match=r"^the PDF draws forms and images \(XObjects\) more than 10000 times$"):
            text_layer(body)
        assert time.perf_counter() - started < 5

    def test_a_chain_within_the_caps_reads(self) -> None:
        assert [line.text for line in text_layer(_page(b"/X Do", b"/X Do /X Do", _TEXT))] == ["aa"]  # drawn twice

    def test_streams_decoded_past_the_cap_raise(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(flatread._pdf, "_DECODED_MAX", 1 << 20)
        body = _page(_TEXT + b" " * (2 << 20), flate=True)
        assert len(body) < 4 << 10
        with pytest.raises(ReadError, match=rf"^{_DECODED_PAST}$"):
            text_layer(body)
        assert [line.text for line in text_layer(_page(_TEXT + b" " * 1000, flate=True))] == ["a"]

    @pytest.mark.parametrize("by", ["pages", "contents", "form"], ids=["by pages", "in a page's contents", "a form"])
    def test_a_stream_counts_each_time_it_is_drawn(self, by: str, monkeypatch: pytest.MonkeyPatch) -> None:
        # Until 2026-11-29 a stream counted once, however often drawn: ten pages drawing 1 MB took 13 s, 1.3 s a page
        monkeypatch.setattr(flatread._pdf, "_DECODED_MAX", 1 << 20)
        assert "".join(line.text for line in text_layer(_drawn(3, by))) == "aaa"
        with pytest.raises(ReadError, match=rf"^{_DECODED_PAST}$"):
            text_layer(_drawn(4, by))

    def test_a_stream_with_a_damaged_checksum_inflates_in_linear_time(self) -> None:
        stream = zlib.compress(_TEXT + b" " * (16 << 20), 9)
        damaged = stream[:-1] + bytes([stream[-1] ^ 1])
        token = flatread._pdf._BUDGET.set(flatread._pdf._Budget())  # as during a read
        try:
            started = time.perf_counter()
            assert pdftypes.decompress_corrupted(damaged) == _TEXT + b" " * (16 << 20)  # pdfminer's own took 6 s
            assert time.perf_counter() - started < 2
            with pytest.raises(zlib.error):
                pdftypes.decompress_corrupted(b"\0" + stream[1:])  # an error before the last three bytes
        finally:
            flatread._pdf._BUDGET.reset(token)

    def test_during_a_read_the_decoders_decode_as_pdfminers_own(self) -> None:
        lzw = bytes.fromhex("800b6050220c0c8501")  # the PDF reference's LZW example
        token = flatread._pdf._BUDGET.set(flatread._pdf._Budget())
        try:
            assert pdftypes.lzwdecode(lzw) == flatread._pdf._PDFMINER_LZW(lzw)
            cut = zlib.compress(b"abc")[:-2]  # a stream cut short, no error in its last bytes
            assert pdftypes.decompress_corrupted(cut) == flatread._pdf._PDFMINER_DAMAGED(cut) == b"abc"
            with pytest.raises(zlib.error, match="incomplete or truncated stream"):
                pdftypes.zlib.decompress(zlib.compress(b"abc")[:-2])
        finally:
            flatread._pdf._BUDGET.reset(token)

    def test_outside_a_read_pdfminers_own_decoders_run(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(flatread._pdf, "_DECODED_MAX", 1)
        assert pdftypes.zlib.decompress(zlib.compress(b"abc")) == b"abc"
        with pytest.raises(zlib.error, match="incomplete or truncated stream"):
            pdftypes.zlib.decompress(zlib.compress(b"abc")[:-2])
        called: list[str] = []
        monkeypatch.setattr(flatread._pdf, "_PDFMINER_DAMAGED", lambda data: called.append("damaged") or data)
        monkeypatch.setattr(flatread._pdf, "_PDFMINER_LZW", lambda data: called.append("lzw") or data)
        assert pdftypes.decompress_corrupted(b"x") == b"x"
        assert pdftypes.lzwdecode(b"y") == b"y"
        assert called == ["damaged", "lzw"]

    def test_characters_past_a_pages_cap_or_the_bodys_raise(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(flatread._pdf, "_PAGE_CHARS_MAX", 10)
        with pytest.raises(ReadError, match=r"^a page of the PDF draws more than 10 characters$"):
            text_layer(pdf(["abcdefghijk"]))
        assert len(text_layer(pdf(["abcdefghij"], ["abcdefghij"]))) == 2
        monkeypatch.setattr(flatread._pdf, "_CHARS_MAX", 15)
        with pytest.raises(ReadError, match=r"^the PDF draws more than 15 characters$"):
            text_layer(pdf(["abcdefghij"], ["abcdefghij"]))

    @pytest.mark.parametrize(
        "damage",
        [
            (b"trailer\n<<", b"trailerRoot\n<<"),
            (b"/Root 1 0 R", b"/Root 1 0 R /Encrypt << /Filter /Standard /V 1 /R 2 /O (x) /U (y) /P 0 >>"),
        ],
        ids=["an AssertionError: a name glued to trailer", "a struct.error: an /Encrypt without an /ID"],
    )
    def test_pdfminers_other_errors_are_read_errors(self, damage: tuple[bytes, bytes]) -> None:
        with pytest.raises(ReadError, match=r"^the body is not a readable PDF: "):
            text_layer(pdf(["ACME 100 01/15/2024"]).replace(*damage))


# -- Pdf: a PDF's records read out of its lines, and the Layout that finds a table by its columns' places --------------


class _Trade(msgspec.Struct, frozen=True, gc=False):
    asset: str
    shares: int
    day: Annotated[dt.date, fr.Format("%m/%d/%Y")]
    note: str | None


class _Words:
    """Each line ``ASSET SHARES DAY [NOTE]``: the cells by position, split on spaces, a note it lacks no value."""

    def records(
        self, lines: Sequence[fx.PdfLine], layout: fr.Layout | None, read: fx.ReadContext
    ) -> list[Mapping[str, str]]:
        del layout, read
        return [dict(zip(("asset", "shares", "day", "note"), line.words.split(" ", 3), strict=False)) for line in lines]


_TRADES = fr.Reader(_Trade, fr.Pdf(_Words()))


def test_each_line_s_cells_are_typed_by_the_struct() -> None:
    body = pdf(["ACME 100 01/15/2024", "BETA 7 02/01/2024 a gift"])
    assert _TRADES.rows(body) == [
        _Trade("ACME", 100, dt.date(2024, 1, 15), None),
        _Trade("BETA", 7, dt.date(2024, 2, 1), "a gift"),
    ]
    assert _TRADES.frame(body).columns == ["asset", "shares", "day", "note"]


def test_a_cell_that_is_not_its_type_raises() -> None:
    with pytest.raises(ReadError, match=r"'shares' cell 'many' is not a whole number: row 1"):
        _TRADES.frame(pdf(["ACME many 01/15/2024"]))


def test_a_record_lacking_a_required_field_raises() -> None:
    # A record names its fields, so a field it lacks is no value, and the typing refuses one every row holds.
    class Short:
        def records(
            self, lines: Sequence[fx.PdfLine], layout: fr.Layout | None, read: fx.ReadContext
        ) -> list[Mapping[str, str]]:
            del layout, read
            return [{"asset": line.text} for line in lines]

    with pytest.raises(ReadError, match=r"^the \['shares', 'day'\] columns have an empty cell, .*: row 1$"):
        fr.Reader(_Trade, fr.Pdf(Short())).frame(pdf(["ACME"]))


def test_a_pdf_of_no_records_raises_unless_the_reader_takes_none() -> None:
    class Empty:
        def records(
            self, lines: Sequence[fx.PdfLine], layout: fr.Layout | None, read: fx.ReadContext
        ) -> list[Mapping[str, str]]:
            del lines, layout, read
            return []

    with pytest.raises(ReadError, match="the body is a header and no rows"):
        fr.Reader(_Trade, fr.Pdf(Empty())).frame(pdf(["a title"]))
    assert fr.Reader(_Trade, fr.Pdf(Empty()), empty=True).rows(pdf(["a title"])) == []


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (b"", "^the body is empty$"),
        (b"not a pdf", "^the body is not a readable PDF: "),
        (pdf(["ACME 100 01/15/2024"])[:200], "^the body is not a readable PDF: "),
        (pdf([]), "^the PDF has no text layer: a scanned document$"),
    ],
    ids=["empty", "not-a-pdf", "cut", "no-text-layer"],
)
def test_a_body_with_no_readable_text_layer_raises(body: bytes, error: str) -> None:
    with pytest.raises(ReadError, match=error):
        text_layer(body)
    with pytest.raises(ReadError, match=error):
        _TRADES.frame(body)


class _Positions(msgspec.Struct, frozen=True, gc=False):
    position: str
    organization: str | None


class _PositionsTable:
    """A header line ``Position  Organization``, then rows of lines no more than the layout's gap apart."""

    def records(
        self, lines: Sequence[fx.PdfLine], layout: fr.Layout | None, read: fx.ReadContext
    ) -> list[Mapping[str, str]]:
        del read
        assert layout is not None
        head, *runs = layout.runs(lines)
        edges = layout.edges(head[0], ["position", "organization"])
        assert edges is not None
        return [dict(zip(("position", "organization"), layout.cells(run, edges), strict=True)) for run in runs]


_LAYOUT = fr.Layout(row_gap=12.0, slack=3.0)


def _line(page: int, top: float, *drawn: tuple[float, str]) -> fx.PdfLine:
    """Draw a line of the cells *drawn*, each its left edge and text, every character 4 points wide."""
    return fx.PdfLine(page, top, tuple((x + 4 * i, c) for x, text in drawn for i, c in enumerate(f"{text} ")))


def test_a_laid_out_pdf_reads_top_to_bottom_and_joins_one_baseline_s_segments() -> None:
    body = pdf([(72, 600, "Trustee"), (300, 600.4, "Estate of"), (72, 700, "Position"), (300, 700, "Organization")])
    assert [line.words for line in _LAYOUT.lines(text_layer(body))] == ["Position Organization", "Trustee Estate of"]
    assert fr.Reader(_Positions, fr.Pdf(_PositionsTable(), layout=_LAYOUT)).rows(body) == [
        _Positions("Trustee", "Estate of")
    ]


def test_a_column_s_cell_is_every_character_at_or_right_of_its_edge_less_the_slack() -> None:
    edges = [25.0, 200.0]
    lines = [_line(0, 700, (23, "Trustee"), (198, "Estate of")), _line(0, 689, (10, "and heir"), (198, "Brown"))]
    assert _LAYOUT.cells(lines, edges) == ["Trustee and heir", "Estate of Brown"]
    assert _LAYOUT.cells([_line(0, 700, (197, "Estate"))], edges) == ["", "Estate"]
    assert _LAYOUT.cells([_line(0, 700, (196, "Estate"))], edges) == ["E", "state"]


def test_the_edges_are_each_label_s_first_word_in_order_in_any_case() -> None:
    header = _line(0, 700, (25, "POSITION"), (200, "Name of Organization"))
    assert _LAYOUT.edges(header, ["position", "name of organization"]) == [25.0, 200.0]
    assert _LAYOUT.edges(header, ["name", "position"]) is None
    assert _LAYOUT.edges(header, ["pos"]) is None


def test_a_row_is_a_run_of_lines_no_more_than_the_gap_apart_a_page_break_ending_it() -> None:
    lines = [_line(0, 700, (25, "a")), _line(0, 688, (25, "b")), _line(0, 675, (25, "c")), _line(1, 700, (25, "d"))]
    assert [[line.words for line in run] for run in _LAYOUT.runs(lines)] == [["a", "b"], ["c"], ["d"]]


def test_no_slack_gives_a_character_left_of_an_edge_to_the_column_before() -> None:
    edges = [25.0, 200.0]
    tight = fr.Layout(row_gap=12.0)
    assert tight.cells([_line(0, 700, (198, "E"))], edges) == ["E", ""]
    assert tight.cells([_line(0, 700, (200, "E"))], edges) == ["", "E"]
    assert _LAYOUT.cells([_line(0, 700, (198, "E"))], edges) == ["", "E"]
