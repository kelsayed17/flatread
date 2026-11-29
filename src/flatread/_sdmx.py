"""An SDMX message read as it streams in: its namespaces, a cap on what lies outside its series, its data sets."""

from collections.abc import Mapping
from typing import IO, Final, Literal

from lxml import etree

from flatread._zip import _Inflating
from flatread.errors import ReadError, UnknownLayoutError

type Version = Literal["1.0", "2.1"]


#: Each version's namespaces, under the prefixes its specification's own examples write.
_NAMESPACES: Final[Mapping[Version, Mapping[str, str]]] = {
    "1.0": {
        "message": "http://www.SDMX.org/resources/SDMXML/schemas/v1_0/message",
        "structure": "http://www.SDMX.org/resources/SDMXML/schemas/v1_0/structure",
        "common": "http://www.SDMX.org/resources/SDMXML/schemas/v1_0/common",
    },
    "2.1": {
        "mes": "http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message",
        "str": "http://www.sdmx.org/resources/sdmxml/schemas/v2_1/structure",
        "com": "http://www.sdmx.org/resources/sdmxml/schemas/v2_1/common",
    },
}


#: The most bytes of a message read outside its series in a row (its header, what lies between two series): the
#: parsed elements a read holds beside its series, which only a series' end clears.
_LOOSE: Final = 1 << 20


class _Metered:
    """A message's stream for iterparse, which refuses more than :data:`_LOOSE` bytes in a row read outside a series."""

    def __init__(self, name: str, stream: IO[bytes] | _Inflating) -> None:
        self._name = name
        self._stream = stream
        #: Whether the parse is outside any series: the reader sets it as each series starts and ends.
        self.outside = True
        self._loose = 0
        #: The line and column of the last byte read that is no whitespace, as :func:`~flatread.markup._end` gives a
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
            if self._loose > _LOOSE:
                msg = f"{self._name} holds over {_LOOSE} bytes outside its series"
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
