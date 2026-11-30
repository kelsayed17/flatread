"""What a stage of a format's own implements, and the values a read passes it: the protocols and the grids.

A reader is built from stage values (:mod:`flatread`); a stage the built-in ones lack is a class implementing
one protocol: :class:`Source` (opens the body as a stream), :class:`Parser` (a format: reads it into a :data:`Grid`, a
:class:`Lines` or :class:`Cells`), :class:`TableFinder` (finds its :class:`Table`), :class:`HeaderRule` (names its
columns), :class:`Shaper` (reshapes it), :class:`Cleaner` (cleans a column's text) or :class:`Records` (a PDF's records
out of its lines). Each is handed the read's :class:`ReadContext`, where it notes what the stages after it need, and
each protocol's docstring names the members beside its methods that the reader reads off a stage of it, among them
``check(columns, stages)``, which every kind of stage may define and the reader calls when it is built, handed the
reader's :class:`Stages`. A header rule, a shaper and a cleaner are handed the row struct's fields as :class:`Column`
values, and a records stage a page's lines as :class:`PdfLine` values. A format that knows its labels (a document's
records) returns :func:`records_of` its frame of text, a grid whose every row is a row under the frame's columns; a
stage that renames or picks a :class:`Table`'s columns does so by its ``renamed`` and ``selected``, in every frame. A
page read its own way subclasses :class:`~flatread.Html` or :class:`~flatread.HtmlRecords`, whose methods take each
:data:`Element` of the parsed page (its tables, rows and cells) and return :class:`HtmlRows`, laid out by
:func:`table_header` and :func:`table_cells` and each cell's text read by :func:`cell_text`, which load the HTML parser
on their first use, as a page's format does. An ``XmlRecords`` whose namespaces are a callable is handed each
document's :data:`Root`. A stage built on another reader reads by :func:`frame_and_context`, which returns the read's
context beside its frame.
"""

import importlib
import typing

from flatread._columns import Column
from flatread._markup import Root
from flatread._model import (
    Cells,
    Cleaner,
    Element,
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
    Stages,
    Stream,
    Table,
    TableFinder,
)
from flatread._pages import HtmlRows
from flatread._reader import frame_and_context
from flatread._stages import records_of

if typing.TYPE_CHECKING:
    from flatread._html import cell_text, table_cells, table_header

#: The HTML helpers, each imported from the module that loads the html extra's parser on its first use.
_HTML: typing.Final = ("cell_text", "table_cells", "table_header")


def __getattr__(name: str) -> object:
    """Return the HTML helper *name*, importing its module, and with it the HTML parser, on its first use."""
    if name not in _HTML:
        msg = f"module 'flatread.extend' has no attribute {name!r}"
        raise AttributeError(msg)
    value = getattr(importlib.import_module("flatread._html"), name)
    globals()[name] = value  # its later uses find it without this function
    return value


def __dir__() -> list[str]:
    """Return the module's names, each HTML helper's among them before its first use."""
    return sorted({*globals(), *__all__})


__all__ = [
    "Cells",
    "Cleaner",
    "Column",
    "Element",
    "Grid",
    "HeaderRule",
    "HtmlRows",
    "Kind",
    "Lines",
    "Parser",
    "PdfLine",
    "ReadContext",
    "Records",
    "Root",
    "Shaper",
    "Source",
    "Stages",
    "Stream",
    "Table",
    "TableFinder",
    "cell_text",
    "frame_and_context",
    "records_of",
    "table_cells",
    "table_header",
]
