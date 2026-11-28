"""What a stage of a format's own implements, and the values a read passes it: the protocols and the grids.

A reader is built from stage values (:mod:`flatread.next`); a stage the built-in ones lack is a class implementing
one protocol: :class:`Source` (opens the body as a stream), :class:`Format` (reads it into a :data:`Grid`, a
:class:`Lines` or :class:`Cells`), :class:`TableFinder` (finds its :class:`Table`), :class:`HeaderRule` (names its
columns), :class:`Shape` (reshapes it), :class:`Cleaner` (cleans a column's text) or :class:`Records` (a PDF's records
out of its lines). Each is handed the read's :class:`ReadContext`, where it notes what the stages after it need. An
HTML records stage returns :class:`HtmlRows`.

Not yet stable: this module's names may change in any 0.x release.
"""

from flatread.next._model import (
    Cells,
    Cleaner,
    Format,
    Grid,
    HeaderRule,
    Kind,
    Lines,
    ReadContext,
    Records,
    Shape,
    Source,
    Stream,
    Table,
    TableFinder,
)
from flatread.next._pages import HtmlRows

__all__ = [
    "Cells",
    "Cleaner",
    "Format",
    "Grid",
    "HeaderRule",
    "HtmlRows",
    "Kind",
    "Lines",
    "ReadContext",
    "Records",
    "Shape",
    "Source",
    "Stream",
    "Table",
    "TableFinder",
]
