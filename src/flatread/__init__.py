"""Read publishers' flat files strictly into typed rows: every cell its value, a word for no value, or an error.

A reader is a row struct and the stages that read its file: ``Reader(Row, Csv(separator="|"), table=Trailer(...),
shape=Long(...), cells=[Padded()], source=Zip(...))``. Each stage is one frozen value with one job, configured by
keyword; a stage with one required setting may take it first, unnamed (``Trailer(pattern)``). A read has two
outputs: ``reader.frame(body)``, a polars DataFrame of the struct's fields, and ``reader.rows(body)``, a list of the
struct. A cell that is not its field's value raises :class:`~flatread.errors.ReadError`, naming its row and its
column; a reader declared wrong raises :class:`~flatread.errors.LayoutError` when it is built.

* field markers (:mod:`flatread.fields`): :class:`Label`, :class:`Format`, :class:`AsWritten`, :class:`Flag`,
  :class:`Joined`, :class:`Span`, :class:`Cell`, :class:`Link`, :class:`NonFinite`, :class:`NumberText`,
  :class:`Carried`, :class:`Numbered` (a field no cell holds, each row's number), :class:`Spilled` (an unquoted file's
  text field that may hold its separator), :class:`Annotation` (an SDMX series' field read from its annotation of a
  type); a text field's pattern is msgspec's own ``Meta(pattern=...)``, which every read searches for as msgspec
  does, with Python's ``re``;
* sources: :class:`Zip`, :class:`Transcoded`; and beside the reader, :func:`stream_zip`, one member of a zip too large
  to hold, its bytes yielded as an async download arrives;
* formats: :class:`Csv`, :class:`Fixed`, :class:`Sheet`, :class:`Text`, :class:`Pdf` (laid out by a
  :class:`Layout`), :class:`Sdmx` (a row per observation, or per series), :class:`Html`, :class:`HtmlRecords`,
  :class:`Xml`, :class:`XmlRecords`, and :class:`Derived` (a file another reader reads first);
* table finders: :class:`Header` (the default), :class:`Headerless`, :class:`Preamble`, :class:`Titled`,
  :class:`Trailer`, :class:`Noted`, :class:`Beside`, :class:`Sectioned` (one of several tables one after another),
  :class:`Cut`, :class:`Found`, :class:`Given`, :class:`Report`; a finder's header rule: :class:`Headers`,
  :class:`Named`;
* shapes: :class:`Long`, :class:`Keyed`, :class:`Observations`;
* cleaners: :class:`Padded`, :class:`Thousands`.

A read's errors are in :mod:`flatread.errors`, and what a stage of one's own implements in :mod:`flatread.extend`. The
markers load with this module and each stage on its first use, so a module that only declares row structs imports no
polars, and importing flatread loads no parser. An extra brings a format's parser: ``xml`` lxml, for :class:`Xml` and
:class:`XmlRecords`; ``html`` Scrapling and lxml, for :class:`Html` and :class:`HtmlRecords`; ``pdf`` pdfminer.six, for
:class:`Pdf`; and ``excel`` xlrd, for a BIFF3 or BIFF4 workbook under :class:`Sheet`. Building an ``Xml`` or
``XmlRecords`` stage loads lxml (an ``XmlRecords`` reader compiles its paths by it), and every other format loads its
parser only when a body of it is read. A stage whose extra is not installed raises ``LayoutError`` naming it as it is
built (``Html reads HTML through scrapling and lxml: install flatread[html]``), and a BIFF3 or BIFF4 workbook, which
only its body reveals, ``ReadError`` as it is read.
"""

import importlib
import typing

from flatread.fields import (
    Annotation,
    AsWritten,
    Carried,
    Cell,
    Flag,
    Format,
    Joined,
    Label,
    Link,
    NonFinite,
    Numbered,
    NumberText,
    Span,
    Spilled,
)

if typing.TYPE_CHECKING:
    from flatread._headers import Headers, Named
    from flatread._markup import Xml, XmlRecords
    from flatread._pages import Html, HtmlRecords
    from flatread._reader import Reader
    from flatread._reports import Keyed, Report, Text
    from flatread._stages import (
        Beside,
        Csv,
        Cut,
        Derived,
        Fixed,
        Found,
        Given,
        Header,
        Headerless,
        Layout,
        Long,
        Noted,
        Observations,
        Padded,
        Pdf,
        Preamble,
        Sdmx,
        Sectioned,
        Sheet,
        Thousands,
        Titled,
        Trailer,
        Transcoded,
        Zip,
        stream_zip,
    )

#: Each stage's module, imported on the stage's first use: what declares row structs alone imports no polars.
_STAGES: typing.Final = {
    "flatread._headers": ("Headers", "Named"),
    "flatread._markup": ("Xml", "XmlRecords"),
    "flatread._pages": ("Html", "HtmlRecords"),
    "flatread._reader": ("Reader",),
    "flatread._reports": ("Keyed", "Report", "Text"),
    "flatread._stages": (
        "Beside",
        "Csv",
        "Cut",
        "Derived",
        "Fixed",
        "Found",
        "Given",
        "Header",
        "Headerless",
        "Layout",
        "Long",
        "Noted",
        "Observations",
        "Padded",
        "Pdf",
        "Preamble",
        "Sdmx",
        "Sectioned",
        "Sheet",
        "Thousands",
        "Titled",
        "Trailer",
        "Transcoded",
        "Zip",
        "stream_zip",
    ),
}
_WHERE: typing.Final = {name: module for module, names in _STAGES.items() for name in names}


def __getattr__(name: str) -> object:
    """Return the stage *name*, importing its module on its first use."""
    if (module := _WHERE.get(name)) is None:
        msg = f"module 'flatread' has no attribute {name!r}"
        raise AttributeError(msg)
    value = getattr(importlib.import_module(module), name)
    globals()[name] = value  # its later uses find it without this function
    return value


def __dir__() -> list[str]:
    """Return the module's names, every stage's among them before its first use."""
    return sorted({*globals(), *__all__})


__all__ = [
    "Annotation",
    "AsWritten",
    "Beside",
    "Carried",
    "Cell",
    "Csv",
    "Cut",
    "Derived",
    "Fixed",
    "Flag",
    "Format",
    "Found",
    "Given",
    "Header",
    "Headerless",
    "Headers",
    "Html",
    "HtmlRecords",
    "Joined",
    "Keyed",
    "Label",
    "Layout",
    "Link",
    "Long",
    "Named",
    "NonFinite",
    "Noted",
    "NumberText",
    "Numbered",
    "Observations",
    "Padded",
    "Pdf",
    "Preamble",
    "Reader",
    "Report",
    "Sdmx",
    "Sectioned",
    "Sheet",
    "Span",
    "Spilled",
    "Text",
    "Thousands",
    "Titled",
    "Trailer",
    "Transcoded",
    "Xml",
    "XmlRecords",
    "Zip",
    "stream_zip",
]
