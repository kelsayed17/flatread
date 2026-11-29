"""SDMX-ML 1.0 data messages for the tests: a message of series, a series and its observations, its annotations."""

M = b'xmlns:message="http://www.SDMX.org/resources/SDMXML/schemas/v1_0/message"'
X = b'xmlns:common="http://www.SDMX.org/resources/SDMXML/schemas/v1_0/common" xmlns:x="urn:x"'


NOTE = (
    b"<x:Annotations><common:Annotation><common:AnnotationType>Title</common:AnnotationType>"
    b"<common:AnnotationText>%s</common:AnnotationText></common:Annotation></x:Annotations>"
)


def message(*series: bytes) -> bytes:
    return (
        b"<message:MessageGroup "
        + M
        + b" "
        + X
        + b'><x:DataSet id="D" xmlns:k="urn:k">'
        + b"".join(series)
        + b"</x:DataSet></message:MessageGroup>"
    )


def one(name: bytes, obs: bytes, *, note: bytes = NOTE % b"T") -> bytes:
    return b'<k:Series SERIES_NAME="' + name + b'" FREQ="M">' + note + obs + b"</k:Series>"


TWO = (
    b'<x:Obs TIME_PERIOD="2026-01" OBS_VALUE="1.5" OBS_STATUS="A"/>'
    b'<x:Obs OBS_STATUS="M" OBS_VALUE="" TIME_PERIOD="2026-02"/>'
)


#: A series' annotations other than exactly its one ``Title``, each of which a read of series refuses.
UNANNOTATED = [
    b"",
    NOTE.replace(b"Title", b"Other") % b"T",
    NOTE % b"T<x:b/>",
    NOTE.replace(b"</common:Annotation>", b"</common:Annotation>stray") % b"T",
    (NOTE % b"T").replace(b"</x:Annotations>", b"<common:Annotation/></x:Annotations>"),
    (NOTE % b"T")
    .replace(b"<common:Annotation>", b"<x:Annotation>")
    .replace(b"</common:Annotation>", b"</x:Annotation>"),
]


GOOD = one(b"S1", TWO)
