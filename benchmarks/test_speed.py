"""One benchmark per read path, on synthetic bodies, for CodSpeed: ``pytest benchmarks/test_speed.py --codspeed``.

The bodies are made here, at import, so only the read is measured. CodSpeed guards the paths from one change to the
next. Sizes are small: CodSpeed's simulation runs every instruction.
"""

import datetime as dt
import io
import re
import zipfile
from typing import TYPE_CHECKING, Annotated

import msgspec
import pytest

import flatread as fr
from flatread.fields import Format, Label, Span
from tests.support.pdf import pdf
from tests.support.xlsx import workbook

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from pytest_codspeed import BenchmarkFixture

    from flatread import extend as fx
    from flatread.extend import PdfLine


class Hpi(msgspec.Struct, frozen=True):
    year: Annotated[int, Label("Year")]
    month: Annotated[int, Label("Month")]
    geo_name: Annotated[str, Label("GEO_Name")]
    geo_code: Annotated[int | None, Label("GEO_Code")]
    index_nsa: Annotated[float, Label("Index_NSA")]


HPI = fr.Reader(Hpi, fr.Csv(), null_values=["."])


def _hpi(i: int) -> bytes:
    code = "." if i % 7 == 0 else 10000 + i % 400
    return f"{1975 + i // 12 % 50},{i % 12 + 1},Place {i % 400},{code},{100 + i / 997:.4f}\n".encode()


_CSV = b"Year,Month,GEO_Name,GEO_Code,Index_NSA\n" + b"".join(map(_hpi, range(100_000)))
_QUOTED = b"Year,Month,GEO_Name,GEO_Code,Index_NSA\n" + b"".join(
    f'{1975 + i % 50},{i % 12 + 1},"Place {i}\nline two",{i},{i / 7:.4f}\n'.encode() for i in range(10_000)
)


class Tenor(msgspec.Struct, frozen=True):
    day: Annotated[dt.date, Label("DATE"), Format("%Y-%m-%d")]
    tenor: str
    value: float


TENORS = fr.Reader(Tenor, fr.Csv(), shape=fr.Long(keys=re.compile(r"Y\d{2}")))

_WIDE = (
    b"DATE,"
    + b",".join(f"Y{n:02}".encode() for n in range(1, 41))
    + b"\n"
    + b"".join(
        (dt.date(2000, 1, 1) + dt.timedelta(days=i)).isoformat().encode()
        + b"".join(f",{n + i / 1000:.3f}".encode() for n in range(1, 41))
        + b"\n"
        for i in range(2_500)
    )
)


class Rate(msgspec.Struct, frozen=True):
    name: Annotated[str, Label("Name")]
    rate: Annotated[float | None, Label("Rate")]
    count: Annotated[int, Label("Count")]


RATES = fr.Reader(Rate, fr.Sheet(sheet="S"))
RATES_WITH_TOKENS = fr.Reader(Rate, fr.Sheet(sheet="S"), null_values=["."])  # a token in a number column

_SHEET = workbook({"S": [["Name", "Rate", "Count"], *([f"n{i}", i / 7, i] for i in range(10_000))]})
_SHEET_TOKENS = workbook({
    "S": [["Name", "Rate", "Count"], *([f"n{i}", "." if i % 9 == 0 else i / 7, i] for i in range(10_000))]
})  # fmt: skip


class DatedRate(msgspec.Struct, frozen=True):
    day: Annotated[dt.date, Label("Day")]
    name: Annotated[str, Label("Name")]
    rate: Annotated[float | None, Label("Rate")]
    count: Annotated[int, Label("Count")]


DATED_RATES = fr.Reader(DatedRate, fr.Sheet(sheet="S"))

_SHEET_DATES = workbook({
    "S": [
        ["Day", "Name", "Rate", "Count"],
        *([dt.date(2000, 1, 1) + dt.timedelta(days=i), f"n{i}", i / 7, i] for i in range(10_000)),
    ]
})  # fmt: skip


class Station(msgspec.Struct, frozen=True):
    station: Annotated[str, Span(0, 11)]
    year: Annotated[int, Span(11, 15)]
    value: Annotated[float | None, Span(15, 23)]


STATIONS = fr.Reader(Station, fr.Fixed(), table=fr.Headerless())

_FIXED = b"".join(
    f"USC{i % 10_000:08}{1900 + i % 120}{'' if i % 11 == 0 else f'{i / 10:.1f}':>8}\n".encode() for i in range(50_000)
)


def _zipped(name: str, data: bytes) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(name, data)
    return out.getvalue()


ZIPPED_HPI = fr.Reader(Hpi, fr.Csv(), null_values=["."], source=fr.Zip(re.compile(r"hpi\.csv")))
_ZIPPED = _zipped("hpi.csv", _CSV)

# The second of two tables back to back, each opening with its own header line.
SECTIONED_HPI = fr.Reader(
    Hpi, fr.Csv(), null_values=["."], table=fr.Sectioned(re.compile("Year,Month,.*"), at=1, count=2)
)
_SECTIONS = (b"Year,Month,GEO_Name,GEO_Code,Index_NSA\n" + b"".join(map(_hpi, range(20_000)))) * 2


class Sale(msgspec.Struct, frozen=True):
    region: str
    store: str
    units: int
    price: float | None


SALES = fr.Reader(
    Sale,
    fr.Text(),
    table=fr.Report(
        re.compile(r" (?P<store>\S+(?: \S+)*) +(?P<units>-?[0-9][0-9,]*) +(?P<price>\S+) *"),
        header_lines=[re.compile(r" STORE +UNITS +PRICE *")],
        framing=[re.compile(r"SALES REPORT +PAGE +[0-9]+"), re.compile(r"REGION (?P<region>[A-Z]+)")],
    ),
    null_values=["n.a."],
)


def _sales(p: int) -> bytes:
    """Return page *p* of a sales report: its title, header and region lines, then 400 rows, a row a line."""
    rows = (b" Store %d   %d   %b\n" % (r, r * 3, b"n.a." if r % 17 == 0 else b"%d.%02d" % (r, r)) for r in range(400))
    return b"SALES REPORT  PAGE %d\n STORE  UNITS  PRICE\nREGION %b\n" % (
        p,
        b"NORTH" if p % 2 else b"SOUTH",
    ) + b"".join(rows)


_REPORT = b"".join(map(_sales, range(50)))


class Observation(msgspec.Struct, frozen=True):
    series_name: str
    time_period: Annotated[dt.date, Format("%Y-%m")]
    obs_value: float | None
    obs_status: str


_SDMX_ELEMENTS = {
    "root": "message:MessageGroup",
    "data_set": "x:DataSet",
    "observation": "x:Obs",
    "annotations": "x:Annotations",
}


OBSERVATIONS = fr.Reader(
    Observation,
    fr.Sdmx(
        data_set="D",
        root=_SDMX_ELEMENTS["root"],
        data_set_element=_SDMX_ELEMENTS["data_set"],
        observation=_SDMX_ELEMENTS["observation"],
        annotations=_SDMX_ELEMENTS["annotations"],
        series="k:Series",
        namespaces={"x": "urn:x", "k": "urn:k"},
    ),
    shape=fr.Observations(statuses=("A", "M"), absent=("",)),
)


def _series(s: int) -> bytes:
    observations = b"".join(
        b'<x:Obs TIME_PERIOD="%d-%02d" OBS_VALUE="%b" OBS_STATUS="%b"/>'
        % (2000 + i // 12, i % 12 + 1, b"" if i % 13 == 0 else b"%d.%d" % (s, i), b"M" if i % 13 == 0 else b"A")
        for i in range(120)
    )
    return b'<k:Series SERIES_NAME="S%d">%b</k:Series>' % (s, observations)


_SDMX = (
    b'<message:MessageGroup xmlns:message="http://www.SDMX.org/resources/SDMXML/schemas/v1_0/message"'
    b' xmlns:common="http://www.SDMX.org/resources/SDMXML/schemas/v1_0/common" xmlns:x="urn:x">'
    b'<x:DataSet id="D" xmlns:k="urn:k">' + b"".join(map(_series, range(200))) + b"</x:DataSet></message:MessageGroup>"
)


class Trade(msgspec.Struct, frozen=True):
    asset: Annotated[str, Label("Asset")]
    shares: Annotated[int, Label("Shares")]


class _Trades:
    """Each page's rows under its header line, a row a line, as the layout cuts their cells."""

    def records(
        self, lines: Sequence[PdfLine], layout: fr.Layout | None, read: fx.ReadContext
    ) -> list[Mapping[str, str]]:
        del read
        assert layout is not None  # noqa: S101 (the reader's)
        records: list[Mapping[str, str]] = []
        edges: list[float] | None = None
        for line in lines:
            if line.text.startswith("Asset"):
                edges = layout.edges(line, ["Asset", "Shares"])
            elif edges is not None:
                asset, shares = layout.cells([line], edges)
                records.append({"asset": asset, "shares": shares})
        return records


TRADES = fr.Reader(Trade, fr.Pdf(_Trades(), layout=fr.Layout(row_gap=14.0)))


def _page(p: int) -> list[tuple[float, float, str]]:
    """Return page *p* of the trades table: its header line, then 45 rows, a row a line."""
    rows = [((72.0, 720.0 - r * 14, f"Name {p}-{r}"), (300.0, 720.0 - r * 14, str(p * 100 + r))) for r in range(45)]
    return [(72.0, 740.0, "Asset"), (300.0, 740.0, "Shares"), *(cell for row in rows for cell in row)]


_PDF = pdf(*map(_page, range(5)))

CASES: dict[str, tuple[Callable[[bytes], object], bytes]] = {
    "csv": (HPI.frame, _CSV),
    "csv_quoted": (HPI.frame, _QUOTED),
    "csv_long": (TENORS.frame, _WIDE),
    "sheet": (RATES.frame, _SHEET),
    "sheet_tokens": (RATES_WITH_TOKENS.frame, _SHEET_TOKENS),
    "sheet_dates": (DATED_RATES.frame, _SHEET_DATES),
    "fixed_width": (STATIONS.frame, _FIXED),
    "csv_rows": (HPI.rows, _CSV),
    "zip_csv": (ZIPPED_HPI.frame, _ZIPPED),
    "sdmx": (OBSERVATIONS.frame, _SDMX),
    "pdf": (TRADES.frame, _PDF),
    "sectioned": (SECTIONED_HPI.frame, _SECTIONS),
    "report": (SALES.frame, _REPORT),
}


@pytest.mark.parametrize("case", CASES)
def test_read(benchmark: BenchmarkFixture, case: str) -> None:
    read, body = CASES[case]
    read(body)  # the body reads at all, and the first call's one-time costs stay out of the measure
    benchmark(read, body)
