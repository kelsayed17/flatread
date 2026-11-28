"""flatread's next reader, a preview: a row struct and a pipeline of stage values, not a class hierarchy.

``Reader(Row, Csv(separator="|"), table=Trailer(...), shape=Long(...), cells=[Padded()], source=Zip(...))``: each
stage is one frozen value with one job, configured by keyword. A read has two outputs, ``reader.frame(body)`` (a
polars DataFrame of the struct's fields) and ``reader.rows(body)`` (a list of the struct); a field's markers are in
:mod:`flatread.fields`, a read's errors in :mod:`flatread.errors`, and the protocols for a stage of a format's own in
:mod:`flatread.next.extend`.

* sources: :class:`Zip`, :class:`Transcoded`;
* formats: :class:`Csv`, :class:`Fixed`, :class:`Sheet`, :class:`Text`, :class:`Pdf` (laid out by a
  :class:`Layout`), :class:`Sdmx`, :class:`Html`, :class:`HtmlRecords`, :class:`Xml`,
  :class:`XmlRecords`;
* table finders: :class:`Header` (the default), :class:`Headerless`, :class:`Preamble`, :class:`Titled`,
  :class:`Trailer`, :class:`Noted`, :class:`Beside`, :class:`Cut`, :class:`Found`, :class:`Given`, :class:`Report`;
  a finder's header rule: :class:`Headers`, :class:`Named`;
* shapes: :class:`Long`, :class:`Keyed`, :class:`Numbered`, :class:`Observations`, :class:`Derived`;
* cleaners: :class:`Padded`, :class:`Thousands`.

Not yet stable: this module's names may change in any 0.x release.
"""

from flatread.next._headers import Headers, Named
from flatread.next._markup import Xml, XmlRecords
from flatread.next._pages import Html, HtmlRecords
from flatread.next._reader import Reader
from flatread.next._reports import Keyed, Report, Text
from flatread.next._stages import (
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
    Numbered,
    Observations,
    Padded,
    Pdf,
    Preamble,
    Sdmx,
    Sheet,
    Thousands,
    Titled,
    Trailer,
    Transcoded,
    Zip,
)

__all__ = [
    "Beside",
    "Csv",
    "Cut",
    "Derived",
    "Fixed",
    "Found",
    "Given",
    "Header",
    "Headerless",
    "Headers",
    "Html",
    "HtmlRecords",
    "Keyed",
    "Layout",
    "Long",
    "Named",
    "Noted",
    "Numbered",
    "Observations",
    "Padded",
    "Pdf",
    "Preamble",
    "Reader",
    "Report",
    "Sdmx",
    "Sheet",
    "Text",
    "Thousands",
    "Titled",
    "Trailer",
    "Transcoded",
    "Xml",
    "XmlRecords",
    "Zip",
]
