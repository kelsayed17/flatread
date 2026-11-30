"""A PDF's text layer read safely, each page's characters grouped into lines.

Importing it replaces pdfminer's Flate and LZW decoders, for every caller of pdfminer in the process, with ones that
stop at the read's cap during a read of this module's (:func:`text_layer`) and are pdfminer's own outside one.
"""

import contextvars
import io
import struct
import types
import typing
import zlib
from collections.abc import Iterable, Iterator, Sequence
from typing import Final

from pdfminer import pdftypes
from pdfminer.converter import PDFPageAggregator
from pdfminer.layout import LAParams, LTChar, LTContainer, LTLayoutContainer, LTTextLine
from pdfminer.lzw import LZWDecoder
from pdfminer.pdfcolor import PDFColorSpace
from pdfminer.pdfdocument import PDFDocument
from pdfminer.pdffont import PDFFont
from pdfminer.pdfinterp import PDFGraphicState, PDFPageInterpreter, PDFResourceManager, PDFStackT
from pdfminer.pdfpage import PDFPage
from pdfminer.pdfparser import PDFParser
from pdfminer.psexceptions import PSException
from pdfminer.utils import Matrix

from flatread._columns import _NUL
from flatread._model import PdfLine
from flatread.errors import EmptyBodyError, ReadError

# What pdfminer raises on bytes it cannot open or read. PSException is the base of its own tree (PDFSyntaxError, PSEOF,
# PDFEncryptionError, …): every failure on 221 damaged copies of a real filing was one. pdfminer is pure Python and
# lets builtin errors escape from a malformed object graph, so those are caught too, around the extraction alone: an
# assert on a damaged trailer (``trailerRoot``), struct.error packing an /Encrypt without an /ID, an overflow.
_UNREADABLE: Final = (
    PSException,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
    RecursionError,
    AssertionError,
    ArithmeticError,
    struct.error,
)

#: The most bytes a body's streams may decode to, all told, a content stream's counted again each time a page or a form
#: draws it after the first: a House filing's decode to 200 kB (measured).
_DECODED_MAX: Final = 1 << 27
#: The most forms (XObjects) deep one may draw another.
_NESTED_MAX: Final = 16
#: The most times a body's pages may draw a form or an image (an XObject), all told: a House filing's twice.
_DRAWN_MAX: Final = 10_000
#: The most characters one page may draw, each held as a pdfminer object until the page is grouped into lines.
_PAGE_CHARS_MAX: Final = 200_000
#: The most characters a body's pages may draw, all told.
_CHARS_MAX: Final = 5_000_000


class _Budget:
    """What one body's read has spent of each cap."""

    def __init__(self) -> None:
        self.decoded = self.nested = self.drawn = self.page_chars = self.chars = 0


#: The read in progress's budget, which pdfminer's stream decoders see: none outside :func:`text_layer`.
_BUDGET: Final = contextvars.ContextVar[_Budget | None]("_BUDGET", default=None)


def _decoded(data: bytes, budget: _Budget) -> bytes:
    """Return *data*, bytes a stream decoded to, counted against the read's cap, which raises ``ReadError`` past it."""
    budget.decoded += len(data)
    if budget.decoded > _DECODED_MAX:
        msg = f"the PDF's streams decode to more than {_DECODED_MAX} bytes, a page's or a form's each time it is drawn"
        raise ReadError(msg)
    return data


def _limit(budget: _Budget) -> int:
    """Return the most bytes the next decode may yield: one past what is left of the read's cap (zlib's max_length)."""
    return _DECODED_MAX - budget.decoded + 1


#: pdfminer's own decoders, which a stream decoded outside a read of this module's gets.
_PDFMINER_DAMAGED: Final = pdftypes.decompress_corrupted
_PDFMINER_LZW: Final = pdftypes.lzwdecode


def _inflate(data: bytes) -> bytes:
    """Return *data* inflated, as ``zlib.decompress`` does, but never more than one byte past the read's cap.

    A stream cut short raises ``zlib.error`` as zlib does, uncounted: pdfminer then reads it with
    :func:`_inflate_damaged`. Outside a read of this module's, ``zlib.decompress`` itself.
    """
    if (budget := _BUDGET.get()) is None:
        return zlib.decompress(data)
    inflater = zlib.decompressobj()
    limit = _limit(budget)
    inflated = inflater.decompress(data, limit)
    if inflater.eof or len(inflated) == limit:
        return _decoded(inflated, budget)
    msg = "Error -5 while decompressing data: incomplete or truncated stream"
    raise zlib.error(msg)


def _inflate_damaged(data: bytes) -> bytes:
    """Return what pdfminer's ``decompress_corrupted`` does, in linear time and within the read's cap.

    That is the bytes *data* inflates to before an error in its last three bytes (a damaged checksum), or all of them
    for a stream cut short; an error before the last three raises ``zlib.error``. pdfminer's own feeds a byte at a time
    and adds each output to the last, quadratic in what it inflates (16 MB took 6 s). Outside a read of this module's,
    pdfminer's own.
    """
    if (budget := _BUDGET.get()) is None:
        return _PDFMINER_DAMAGED(data)
    inflater = zlib.decompressobj()
    cut = max(len(data) - 3, 0)
    inflated = [_decoded(inflater.decompress(data[:cut], _limit(budget)), budget)]
    for at in range(cut, len(data)):
        try:
            inflated.append(_decoded(inflater.decompress(data[at : at + 1], _limit(budget)), budget))
        except zlib.error:
            break
    return b"".join(inflated)


def _lzw(data: bytes) -> bytes:
    """Return *data* decoded as pdfminer's ``lzwdecode`` does, stopping past the read's cap; outside a read, its own."""
    if (budget := _BUDGET.get()) is None:
        return _PDFMINER_LZW(data)
    return b"".join(_decoded(chunk, budget) for chunk in LZWDecoder(io.BytesIO(data)).run())


# shortcut: RunLength, ASCII85 and ASCIIHex decode at most 64 times their input and are counted only through the Flate
# or LZW stream they feed, if any; wrap them too if a body ever chains one after another filter.
vars(pdftypes).update(
    zlib=types.SimpleNamespace(decompress=_inflate, decompressobj=zlib.decompressobj, error=zlib.error),
    decompress_corrupted=_inflate_damaged,
    lzwdecode=_lzw,
)


def _joined(segments: Sequence[PdfLine]) -> PdfLine:
    """Return one line of *segments* on one baseline: left to right, a space before each, at the first's top."""
    chars: list[tuple[float, str]] = []
    for segment in sorted(segments, key=lambda segment: segment.chars[0][0]):
        chars.extend([(segment.chars[0][0], " ")] if chars else [])
        chars.extend(segment.chars)
    # sorted() is stable: each segment's characters, and the space opening it, keep their order
    return PdfLine(segments[0].page, segments[0].top, tuple(sorted(chars, key=lambda c: c[0])))


def text_layer(body: bytes) -> list[PdfLine]:
    """Return each page's lines, page by page, in the order each page draws them.

    An empty body, or one of whitespace alone, raises ``EmptyBodyError``, as every format's does; bytes pdfminer cannot
    read, a PDF with no text layer and one past a cap (the module's) raise ``ReadError``. ``create_pages``, not
    ``get_pages``, which logs a warning for every PDF carrying the "do not extract" flag, as the House's do.
    """
    if not body.strip():
        msg = "the body is empty"
        raise EmptyBodyError(msg)
    budget = _Budget()
    token = _BUDGET.set(budget)
    try:
        lines = [PdfLine(n, line.y1, tuple(_chars(line))) for n, line in _grouped_lines(body, budget)]
    except ReadError:
        raise  # a cap, named as it is
    except _UNREADABLE as exc:
        msg = f"the body is not a readable PDF: {exc}"
        raise ReadError(msg) from exc
    finally:
        _BUDGET.reset(token)
    if not any(line.text.strip() for line in lines):
        msg = "the PDF has no text layer: a scanned document"
        raise ReadError(msg)
    return lines


def _grouped_lines(body: bytes, budget: _Budget) -> Iterator[tuple[int, LTTextLine]]:
    """Yield each page's number and its lines: pdfminer's grouper over the page's characters as drawn, in *budget*."""
    laparams = LAParams()
    resources = PDFResourceManager()
    device = _Aggregator(resources, budget)
    interpreter = _Interpreter(resources, device, budget)
    for n, page in enumerate(PDFPage.create_pages(PDFDocument(PDFParser(io.BytesIO(body))))):
        budget.page_chars = 0
        interpreter.process_page(page)
        layout = device.get_result()
        if drawn := list(_drawn(layout)):
            for line in LTLayoutContainer(layout.bbox).group_objects(laparams, drawn):
                line.analyze(laparams)  # inserts the inter-word spaces (word_margin) and the line's end
                yield n, line


class _Aggregator(PDFPageAggregator):
    """pdfminer's page aggregator, without layout analysis (the characters as drawn), each one counted."""

    def __init__(self, resources: PDFResourceManager, budget: _Budget) -> None:
        super().__init__(resources, laparams=None)
        self._budget = budget

    @typing.override
    def render_char(
        self,
        matrix: Matrix,
        font: PDFFont,
        fontsize: float,
        scaling: float,
        rise: float,
        cid: int,
        ncs: PDFColorSpace,
        graphicstate: PDFGraphicState,
    ) -> float:
        self._budget.page_chars += 1
        self._budget.chars += 1
        if self._budget.page_chars > _PAGE_CHARS_MAX:
            msg = f"a page of the PDF draws more than {_PAGE_CHARS_MAX} characters"
            raise ReadError(msg)
        if self._budget.chars > _CHARS_MAX:
            msg = f"the PDF draws more than {_CHARS_MAX} characters"
            raise ReadError(msg)
        return super().render_char(matrix, font, fontsize, scaling, rise, cid, ncs, graphicstate)


class _Interpreter(PDFPageInterpreter):
    """pdfminer's page interpreter, what it draws counted against the read's caps.

    Each form or image (XObject) it draws counts, as do how deep forms nest and a content stream's bytes each time it is
    drawn.
    """

    def __init__(self, resources: PDFResourceManager, device: _Aggregator, budget: _Budget) -> None:
        super().__init__(resources, device)
        self._device = device
        self._budget = budget

    @typing.override
    def dup(self) -> _Interpreter:
        return _Interpreter(self.rsrcmgr, self._device, self._budget)

    @typing.override
    def execute(self, streams: Sequence[object]) -> None:
        # pdfminer decodes a stream once and keeps its bytes, which each page or form drawing it parses again, so each
        # draw after the first counts them again, as a stream of its own would: ten pages drawing 1 MB took 13 s.
        for stream in map(pdftypes.stream_value, streams):
            if stream.data is None:
                stream.get_data()  # its first draw: decoding it counts its bytes
            else:
                _decoded(stream.data, self._budget)
        super().execute(streams)

    @typing.override
    def do_Do(self, xobjid_arg: PDFStackT) -> None:
        budget = self._budget
        budget.drawn += 1
        if budget.drawn > _DRAWN_MAX:
            msg = f"the PDF draws forms and images (XObjects) more than {_DRAWN_MAX} times"
            raise ReadError(msg)
        if budget.nested == _NESTED_MAX:
            msg = f"the PDF nests forms (XObjects) more than {_NESTED_MAX} deep"
            raise ReadError(msg)
        budget.nested += 1
        try:
            super().do_Do(xobjid_arg)
        finally:
            budget.nested -= 1


def _drawn(items: Iterable[object]) -> Iterator[LTChar]:
    """Yield the characters of a page's layout in the order the page draws them, descending into its containers."""
    for item in items:
        if isinstance(item, LTChar):
            yield item
        elif isinstance(item, LTContainer):
            yield from _drawn(item)


def _chars(line: LTTextLine) -> Iterator[tuple[float, str]]:
    """Yield each character of *line* and its x, a NUL deleted; an inserted space at its left neighbor's x."""
    x = 0.0
    for item in line:
        if isinstance(item, LTChar):
            x = item.x0
        elif item.get_text() == "\n":
            continue  # the line's end, the LTAnno analyze() appends
        # No page shows a NUL: a font may map small-capital glyphs to it in its ToUnicode table (the House's forms,
        # measured), and pdfminer reports what the PDF says, so every one is deleted as each line is built.
        yield from ((x, c) for c in item.get_text().replace(_NUL, ""))
