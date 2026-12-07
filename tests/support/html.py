"""HTML pages for the tests: a table of holdings, a page of meetings under their headings, a table of links."""

import datetime as dt
from typing import Annotated

import msgspec

from flatread.fields import Flag, Format, Label, Link


class Holding(msgspec.Struct, frozen=True, gc=False):
    number: Annotated[int, Label("#")]
    day: Annotated[dt.date, Label("Date"), Format("%m/%d/%Y")]
    name: Annotated[str, Label("Asset Name")]
    rate: Annotated[float | None, Label("Rate")]
    held: Annotated[bool, Label("Held"), Flag(true="Y", false="N")]


HEADER = ("#", "Date", "Asset Name", "Rate", "Held")
ROW = ("1", "04/24/2025", "Acme", "4.5", "Y")


def page(*rows: tuple[str, ...], header: tuple[str, ...] = HEADER, tables: int = 1) -> bytes:
    def tr(cells: tuple[str, ...], tag: str) -> str:
        return "<tr>" + "".join(f"<{tag}>{cell}</{tag}>" for cell in cells) + "</tr>"

    table = f"<table><thead>{tr(header, 'th')}</thead><tbody>{''.join(tr(row, 'td') for row in rows)}</tbody></table>"
    return f"<html><body><p>Holdings</p>{table * tables}</body></html>".encode()


class File(msgspec.Struct, frozen=True, gc=False):
    title: Annotated[str, Label("File")]
    path: Annotated[str, Label("File"), Link()]
    size: Annotated[int, Label("Size")]


class Meeting(msgspec.Struct, frozen=True, gc=False):
    year: int
    month: Annotated[str, Label(".month")]
    link: Annotated[str | None, Label(""), Link()]


def meetings(*parts: str) -> bytes:
    return "".join(parts).encode()


def meeting(month: str, link: str = "") -> str:
    return (
        f'<a class="meeting" href="{link}"><div class="month">{month}</div></a>'
        if link
        else (f'<div class="meeting"><div class="month">{month}</div></div>')
    )


class Shares(msgspec.Struct, frozen=True, gc=False):
    long: Annotated[int, Label("LONG")]
    long_pct: Annotated[float, Label("%")]
    short: Annotated[int, Label("SHORT")]
    short_pct: Annotated[float, Label("%")]


def linked(*cells: str) -> bytes:
    """Return a page of one table, its File column's cells *cells* and its Size each 7."""
    rows = "".join(f"<tr><td>{cell}</td><td>7</td></tr>" for cell in cells)
    return f"<table><tr><th>File</th><th>Size</th></tr>{rows}</table>".encode()
