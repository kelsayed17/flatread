"""flatread's next reader, a preview: a row struct and a pipeline of stage values, not a class hierarchy.

``Reader(Row, Csv(separator="|"), table=Trailer(...), shape=Long(...), cells=[Padded()], source=Zip(...))``: each
stage is one frozen value with one job, configured by keyword. A read has two outputs, ``reader.frame(body)`` (a
polars DataFrame of the struct's fields) and ``reader.rows(body)`` (a list of the struct). A field's markers are here
too, beside the stages that read them (defined in :mod:`flatread.fields`); a read's errors are in
:mod:`flatread.errors`, and the protocols for a stage of a format's own in :mod:`flatread.next.extend`.

* field markers: :class:`Label`, :class:`Format`, :class:`AsWritten`, :class:`Flag`, :class:`Joined`, :class:`Span`,
  :class:`Cell`, :class:`Link`, :class:`NonFinite`, :class:`NumberText`, :class:`Carried`, :class:`Numbered` (a
  field no cell holds, each row's number), :class:`Spilled` (an unquoted file's text field that may hold its
  separator), :class:`Annotation` (an SDMX series' field read from its annotation of a type); a text field's pattern
  is msgspec's own ``Meta(pattern=...)``, which every read checks (7.x's ``Shape`` marker, still read, is not
  exported);
* sources: :class:`Zip`, :class:`Transcoded`; and beside the reader, :func:`stream_zip`, one member of a zip too
  large to hold, its bytes yielded as an async download arrives;
* formats: :class:`Csv`, :class:`Fixed`, :class:`Sheet`, :class:`Text`, :class:`Pdf` (laid out by a
  :class:`Layout`), :class:`Sdmx` (a row per observation, or per series), :class:`Html`, :class:`HtmlRecords`,
  :class:`Xml`, :class:`XmlRecords`, and :class:`Derived` (a file another reader reads first);
* table finders: :class:`Header` (the default), :class:`Headerless`, :class:`Preamble`, :class:`Titled`,
  :class:`Trailer`, :class:`Noted`, :class:`Beside`, :class:`Sectioned` (one of several tables one after another),
  :class:`Cut`, :class:`Found`, :class:`Given`, :class:`Report`; a finder's header rule: :class:`Headers`,
  :class:`Named`;
* shapes: :class:`Long`, :class:`Keyed`, :class:`Observations`;
* cleaners: :class:`Padded`, :class:`Thousands`.

Not yet stable: this module's names may change in any 0.x release.
"""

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
