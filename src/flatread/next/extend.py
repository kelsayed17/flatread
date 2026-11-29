"""What a stage of a format's own implements, and the values a read passes it: the protocols and the grids.

A reader is built from stage values (:mod:`flatread.next`); a stage the built-in ones lack is a class implementing
one protocol: :class:`Source` (opens the body as a stream), :class:`Parser` (a format: reads it into a :data:`Grid`, a
:class:`Lines` or :class:`Cells`), :class:`TableFinder` (finds its :class:`Table`), :class:`HeaderRule` (names its
columns), :class:`Shaper` (reshapes it), :class:`Cleaner` (cleans a column's text) or :class:`Records` (a PDF's records
out of its lines). Each is handed the read's :class:`ReadContext`, where it notes what the stages after it need. A
header rule, a shaper and a cleaner are handed the row struct's fields as :class:`Column` values, and a records stage
a page's lines as :class:`PdfLine` values; an HTML records stage returns :class:`HtmlRows`. A stage built on another
reader reads by :func:`frame_and_context`, which returns the read's context beside its frame.

Not yet stable: this module's names may change in any 0.x release.
"""

from flatread._columns import Column
from flatread.next._model import (
    Cells,
    Cleaner,
    Grid,
    HeaderRule,
    Kind,
    Lines,
    Parser,
    PdfLine,
    ReadContext,
    Records,
    Shaper,
    Source,
    Stream,
    Table,
    TableFinder,
)
from flatread.next._pages import HtmlRows
from flatread.next._reader import frame_and_context

__all__ = [
    "Cells",
    "Cleaner",
    "Column",
    "Grid",
    "HeaderRule",
    "HtmlRows",
    "Kind",
    "Lines",
    "Parser",
    "PdfLine",
    "ReadContext",
    "Records",
    "Shaper",
    "Source",
    "Stream",
    "Table",
    "TableFinder",
    "frame_and_context",
]
