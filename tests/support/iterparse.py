"""The SDMX grid as flatread read it before the native core: lxml's ``iterparse``, the oracle ``read_sdmx`` is held to.

``Iterparsed`` is an ``Sdmx`` whose ``grid`` is ``Sdmx.grid`` as it stood before the native core read SDMX (at
``78c1fd4``), its code and its helpers' (``flatread._sdmx``'s ``_Metered`` and the data set checks) unchanged but for
where they are imported from, and the bound it holds a message to, ``_LOOSE`` where ``Sdmx`` reads it. Its tests,
``tests/test_native.py``'s, read generated messages through both and hold them to one outcome: the same frame, or the
same error.
"""

import typing
from typing import IO

import polars as pl
import polars.selectors as cs
from lxml import etree

import flatread as fr
from flatread import _stages
from flatread._stages import records_of
from flatread._xml import _malformed
from flatread.errors import ReadError, UnknownLayoutError

if typing.TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from flatread._model import Cells, ReadContext, Stream
    from flatread._zip import _Inflating


class _Metered:
    """A message's stream for iterparse, which refuses over ``_stages._LOOSE`` bytes in a row read outside a series."""

    def __init__(self, name: str, stream: IO[bytes] | _Inflating) -> None:
        self._name = name
        self._stream = stream
        #: Whether the parse is outside any series: the reader sets it as each series starts and ends.
        self.outside = True
        self._loose = 0
        #: The line and column of the last byte read that is no whitespace, as :func:`~flatread._xml._end` gives a
        #: whole body's, once the stream is spent: where a fault stands if the message was cut.
        self.end: tuple[int, int] | None = None
        self._last = (1, 0)
        self._lines, self._column = 1, 0

    def read(self, size: int = -1) -> bytes:
        """Return up to *size* more bytes of the message, counting those read outside a series."""
        data = self._stream.read(size)
        if not data:
            self.end = self._last
        elif text := data.rstrip():
            lines = text.count(b"\n")
            tail = len(text) - text.rfind(b"\n") - 1
            self._last = (self._lines + lines, tail + (0 if lines else self._column))
        lines = data.count(b"\n")
        tail = len(data) - data.rfind(b"\n") - 1
        self._lines, self._column = self._lines + lines, tail + (0 if lines else self._column)
        if self.outside:
            self._loose += len(data)
            if self._loose > _stages._LOOSE:
                msg = f"{self._name} holds over {_stages._LOOSE} bytes outside its series"
                raise ReadError(msg)
        return data

    def series(self, *, started: bool) -> None:
        """Note a series started, or ended (the bytes outside a series counted again from none)."""
        self.outside = not started
        self._loose = 0


def _blank(text: str | None) -> bool:
    return text is None or not text.strip()


def _named(node: etree._Element, local: str) -> bool:
    """Whether *node* is an element of the local name *local*, in any namespace or none.

    Not ``etree.QName``, which raises ``ValueError`` for a tag whose prefix no namespace binds (``k:Series``).
    """
    tag = node.tag
    return isinstance(tag, str) and str(tag).rpartition("}")[2] == local


def _between_sets(data_set: etree._Element, tag: str, name: str, *, first: bool) -> None:
    """Refuse a data set that is not the root's child, or one after another with anything between them."""
    parent = data_set.getparent()
    before = data_set.getprevious()
    if (
        parent is None
        or parent.getparent() is not None
        or not (first or (before is not None and before.tag == tag and _blank(before.tail)))
    ):
        msg = f"{name} holds a data set somewhere other than after the last, in its root"
        raise UnknownLayoutError(msg)


def _drop_read(series: etree._Element, parent: etree._Element, local: str, data_set: str, name: str) -> None:
    """Delete the series before *series* in its data set *parent*, each read and cleared: anything else raises."""
    if series.getprevious() is None and not _blank(parent.text):
        msg = f"in the {data_set} data set, {name} holds {parent.text[:200]!r} where a series should be"
        raise UnknownLayoutError(msg)
    while (before := series.getprevious()) is not None:
        if not _named(before, local):
            stray = f"<{before.tag}>" if isinstance(before.tag, str) else repr((before.text or "")[:200])
            msg = f"in the {data_set} data set, {name} holds {stray} where a series should be"
            raise UnknownLayoutError(msg)
        if not _blank(before.tail):
            msg = f"in the {data_set} data set, {name} holds {before.tail.strip()[:200]!r} where a series should be"
            raise UnknownLayoutError(msg)
        del parent[0]


def _only_series(data_set: etree._Element, local: str, set_id: str, name: str) -> None:
    """Refuse a closed data set holding anything after its series, the last of which is still in it, cleared."""
    if not _blank(data_set.text) or any(not _named(child, local) or not _blank(child.tail) for child in data_set):
        msg = f"in the {set_id} data set, {name} holds other than series"
        raise UnknownLayoutError(msg)


class Iterparsed(fr.Sdmx):
    """``Sdmx`` reading its grid through lxml's ``iterparse``, as flatread did before the native core."""

    @typing.override
    def grid(self, stream: Stream, read: ReadContext) -> Cells:
        """Return the data set's observations (each its series' key and its attributes) or series, under the labels."""
        if self.rows == "series":
            return self._series(stream, read)
        namespaces = self._namespaces()
        labels = [column.label for column in read.columns.values()]
        key, *attributes = [self.names(label) for label in labels]
        paths = [
            etree.XPath(f"{self.observation}/@{a}", namespaces=namespaces, smart_strings=False) for a in attributes
        ]
        count = etree.XPath(f"count({self.observation}/@*)", namespaces=namespaces)
        notes = self._tag(self.annotations)
        keys: list[str] = []  # each series' key, a series of observations once
        counts: list[int] = []
        held: list[list[object]] = [[] for _ in attributes]
        name = read.member or "the body"
        for series in self._each(stream, name):
            if (series_key := series.get(key)) is None:
                msg = f"a series of the {self.data_set} data set of {name} carries no {key}"
                raise UnknownLayoutError(msg)
            found = [cells for path in paths if isinstance(cells := path(series), list)]
            observations = len(series) - (series.find(notes) is not None)
            if count(series) != len(attributes) * observations or [len(c) for c in found] != [observations] * len(
                attributes
            ):
                msg = (
                    f"an observation of the series {series_key!r} of the {self.data_set} data set of {name}"
                    f" carries other than {attributes}"
                )
                raise UnknownLayoutError(msg)
            if observations:  # a series of none is no row, whatever a polars release's explode makes of an empty list
                keys.append(series_key)
                counts.append(observations)
            for column, cells in zip(held, found, strict=True):
                column.extend(cells)
        # A key a series, repeated for its observations in polars: no Python string an observation.
        repeated = pl.lit(pl.Series(keys, dtype=pl.String)).repeat_by(pl.lit(pl.Series(counts, dtype=pl.UInt32)))
        cells = {label: pl.Series(column, dtype=pl.String) for label, column in zip(labels[1:], held, strict=True)}
        return records_of(pl.DataFrame({labels[0]: pl.select(repeated.explode()).to_series(), **cells}))

    def _series(self, stream: Stream, read: ReadContext) -> Cells:
        """Return the data set's series, each its attributes and its annotations' texts, every series' key once."""
        columns = list(read.columns.values())
        labels = [column.label for column in columns]
        attributes = sorted(self.names(column.label) for column in columns if column.annotation is None)
        kinds = [column.annotation for column in columns if column.annotation is not None]
        tags = [self._tag(name) for name in (self.annotations, *_ANNOTATION)]
        key = self.names(labels[0])
        held: list[list[str | None]] = [[] for _ in labels]
        name = read.member or "the body"
        for series in self._each(stream, name):
            where = f"the series {series.get(key)!r} of the {self.data_set} data set of {name}"
            if sorted(series.attrib) != attributes:
                msg = f"{where} carries {sorted(series.attrib)!r}, not {attributes!r}"
                raise UnknownLayoutError(msg)
            if (texts := _annotated(series, kinds, *tags)) is None:
                msg = f"{where} lacks its annotations {kinds!r}"
                raise UnknownLayoutError(msg)
            described = iter(texts)
            for cells, column in zip(held, columns, strict=True):
                cells.append(next(described) if column.annotation is not None else series.get(self.names(column.label)))
        frame = pl.DataFrame(dict(zip(labels, held, strict=True)), schema=dict.fromkeys(labels, pl.String))
        if len(twice := frame.filter(cs.by_name(labels[0]).is_duplicated())[labels[0]]):
            msg = f"the {self.data_set} data set of {name} lists the series {twice[0]!r} twice"
            raise ReadError(msg)
        return records_of(frame)

    def _each(self, stream: Stream, name: str) -> Iterator[etree._Element]:  # noqa: PLR0912, PLR0915 (one pass checks every part)
        """Yield each series of the data set read, every part of the message checked; each is cleared after."""
        namespaces = self._namespaces()
        data_set, root_tag = self._tag(self.data_set_element), self._tag(self.root)
        notes = self._tag(self.annotations)
        junk = etree.XPath(
            f"count({self.observation}/node()) + count(text()[normalize-space()])", namespaces=namespaces
        )
        # Counted in libxml2: findall would make a Python element of every observation, only to count them.
        observations = etree.XPath(f"count({self.observation})", namespaces=namespaces)
        metered = _Metered(name, stream)  # ty: ignore[invalid-argument-type] (any stream with read())
        sets: list[str] = []
        found = 0
        last: etree._Element | None = None
        parsed = etree.iterparse(
            metered,
            events=("start", "end"),
            tag=(data_set, f"{{*}}{self.series}"),
            resolve_entities=False,
            no_network=True,
            load_dtd=False,
            huge_tree=False,
        )
        try:
            for event, element in ((e, el) for e, el in parsed if etree.iselement(el)):
                if not sets and (root := element.getroottree().getroot().tag) != root_tag:
                    msg = f"the root of {name} is <{root}>, not <{root_tag}>"
                    raise UnknownLayoutError(msg)
                if element.tag == data_set:
                    if event == "start":
                        _between_sets(element, data_set, name, first=not sets)
                        sets.append(element.get(self.id_attribute, ""))
                    else:
                        _only_series(element, self.series, sets[-1], name)
                        if last is not None and (parent := last.getparent()) is not None:
                            parent.remove(last)
                        last = element
                    continue
                metered.series(started=event == "start")
                if event == "start":
                    continue
                parent = element.getparent()
                if parent is None or parent.tag != data_set:
                    msg = f"a <{element.tag}> of {name} sits outside any <{data_set}>"
                    raise UnknownLayoutError(msg)
                if sets[-1] == self.data_set:
                    note = element.find(notes)
                    if (
                        junk(element)
                        or len(element) != typing.cast("float", observations(element)) + (note is not None)
                        or (note is not None and note.getprevious() is not None)
                    ):
                        msg = (
                            f"a series of the {self.data_set} data set of {name}"
                            " holds other than its annotations and observations"
                        )
                        raise UnknownLayoutError(msg)
                    found += 1
                    yield element
                tail = element.tail
                element.clear()
                element.tail = tail
                _drop_read(element, parent, self.series, sets[-1], name)
        except etree.XMLSyntaxError as e:
            raise _malformed(name, e, metered.end) from e
        if last is not None and (last.getnext() is not None or not _blank(last.tail)):
            msg = f"{name} holds other than data sets after its last"
            raise UnknownLayoutError(msg)
        if self.data_set not in sets:
            msg = f"{name} holds no {self.data_set} data set; it holds {sets!r}"
            raise UnknownLayoutError(msg)
        if not found:
            msg = f"the {self.data_set} data set of {name} holds no series"
            raise ReadError(msg)


#: SDMX-ML 1.0's annotation, and its type's and text's elements, each in the common namespace.
_ANNOTATION: typing.Final = ("common:Annotation", "common:AnnotationType", "common:AnnotationText")


def _annotated(series: etree._Element, kinds: Sequence[str], *tags: str) -> list[str] | None:
    """Return the texts of *series*' annotations, one of each of *kinds* in order; ``None`` where they are not those.

    *tags* are the series' annotations element's and :data:`_ANNOTATION`'s, as lxml writes them. A series of no
    annotations element holds none, as one of an empty one does.
    """
    notes_tag, annotation, kind_tag, text_tag = tags
    if (notes := series.find(notes_tag)) is None:
        return None if kinds else []
    if len(notes) != len(kinds) or not _blank(notes.text):
        return None
    texts: list[str] = []
    for note, kind in zip(notes, kinds, strict=True):
        parts = list(note)
        if (
            note.tag != annotation
            or [part.tag for part in parts] != [kind_tag, text_tag]
            or parts[0].text != kind
            or any(len(part) for part in parts)
            or not all(_blank(text) for text in (note.text, note.tail, *(part.tail for part in parts)))
        ):
            return None
        texts.append(parts[1].text or "")
    return texts
