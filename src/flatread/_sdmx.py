"""An SDMX message's namespaces, a cap on what lies outside its series, and the words for each refusal of one."""

from collections.abc import Mapping
from typing import Final, Literal

from flatread.errors import EncodingError, ReadError, TruncatedFileError, UnknownLayoutError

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


#: The most bytes of a message read outside its series at a stretch (its header, what lies between two series): what
#: a read holds beside its series, the text or markup it may have to name, which only a series' start ends.
_LOOSE: Final = 1 << 20


#: Each refusal of a message by the native core (``_native.read_sdmx``), by why: the error it raises, and its words,
#: formatted (``str.format``) with what the core found and the read's names (``Sdmx._refused``).
_REFUSED: Final[Mapping[str, tuple[type[ReadError], str]]] = {
    "cut": (TruncatedFileError, "{name} is not well-formed XML: {0}"),
    "undecoded": (EncodingError, "{name} is not well-formed XML: {0}"),
    "malformed": (ReadError, "{name} is not well-formed XML: {0}"),
    "doctype": (ReadError, "{name} declares a document type, which no SDMX message does: its DTD is not read"),
    "encoding": (EncodingError, "{name} declares the encoding {0!r}: an SDMX message is read in UTF-8 alone"),
    "loose": (ReadError, "{name} holds over {loose} bytes outside its series"),
    "root": (UnknownLayoutError, "the root of {name} is <{0}>, not <{root}>"),
    "placed": (UnknownLayoutError, "{name} holds a data set somewhere other than after the last, in its root"),
    "only": (UnknownLayoutError, "in the {0} data set, {name} holds other than series"),
    "outside": (UnknownLayoutError, "a <{0}> of {name} sits outside any <{data_set_element}>"),
    "content": (UnknownLayoutError, "a series of {held} holds other than its annotations and observations"),
    "stray": (UnknownLayoutError, "in the {0} data set, {name} holds <{1}> where a series should be"),
    "stray_text": (UnknownLayoutError, "in the {0} data set, {name} holds {1!r} where a series should be"),
    "key": (UnknownLayoutError, "a series of {held} carries no {key}"),
    "observation": (UnknownLayoutError, "an observation of the series {0!r} of {held} carries other than {attributes}"),
    "attributes": (UnknownLayoutError, "the series {0!r} of {held} carries {1!r}, not {expected!r}"),
    "annotations": (UnknownLayoutError, "the series {0!r} of {held} lacks its annotations {kinds!r}"),
    "twice": (ReadError, "{held} lists the series {0!r} twice"),
    "after": (UnknownLayoutError, "{name} holds other than data sets after its last"),
    "none": (UnknownLayoutError, "{name} holds no {data_set} data set; it holds {0!r}"),
    "empty": (ReadError, "{held} holds no series"),
}
