"""``docs/examples/README.md`` shows each stage, option and field marker on a small excerpt of a real file it reads.

These checks keep the README and its folder in step: every link in it resolves (an excerpt, a stage's module, another
section), each excerpt has its section, whose block is the file as it is, and every stage, marker and parameter a
heading names is one flatread exports, so a rename cannot leave the README behind.
"""

import annotationlib
import ast
import inspect
import re
from pathlib import Path

from flatread import next as fr

_EXAMPLES = Path(__file__).resolve().parents[1] / "docs" / "examples"
_README = (_EXAMPLES / "README.md").read_text(encoding="utf-8")
#: A section: the excerpt's link opens its first line, then its notes, then its text in a fenced block.
_SHOWN = re.compile(r"^\[`([\w.-]+)`\]\(\1\).*?\n```\n(.*?)\n```$", re.MULTILINE | re.DOTALL)
_LINK = re.compile(r"\]\(([^)]+)\)")


def _anchor(heading: str) -> str:
    """Return the anchor GitHub gives a heading: lower case, punctuation dropped, spaces as hyphens."""
    return re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")


def _text(body: bytes) -> str:
    """Return an excerpt as the README shows it: UTF-8 or else cp1252, a BOM and DOS's end-of-file byte dropped."""
    try:
        text = body.decode()
    except UnicodeDecodeError:
        text = body.decode("cp1252", errors="replace")
    # CRLF reads as LF, and a closing line end is the fence's.
    return text.removeprefix("﻿").replace("\x1a", "").replace("\r\n", "\n").rstrip("\n")


def test_every_link_in_the_readme_resolves() -> None:
    anchors = {_anchor(heading) for heading in re.findall(r"^#+ (.+)$", _README, re.MULTILINE)}
    links = _LINK.findall(_README)
    broken = [link for link in links if link.removeprefix("#") not in anchors and not (_EXAMPLES / link).is_file()]
    assert broken == []


def test_the_readme_shows_every_example_as_its_file_is() -> None:
    shown = dict(_SHOWN.findall(_README))
    files = sorted(path.name for path in _EXAMPLES.iterdir() if path.name != "README.md")
    assert sorted(shown) == files
    assert [name for name in files if shown[name] != _text((_EXAMPLES / name).read_bytes())] == []


def _unknown(token: str) -> list[str]:
    """Return what a heading's code *token* names that flatread lacks: ``Name``, ``Name(param=)`` or ``Name(arg)``.

    A token is an export (``Csv``) or a call of one setting its parameters (``Csv(quote=None)``), where ``...`` stands
    for arguments not shown (``Trailer(...)``, ``Found(section=...)``). Any other positional argument is returned too:
    its parameter is not named, so nothing checks it.
    """
    named = ast.parse(token, mode="eval").body
    call = named if isinstance(named, ast.Call) else None
    name = call.func if call else named
    if not isinstance(name, ast.Name) or name.id not in fr.__all__:
        return [ast.unparse(name)]
    if call is None:
        return []
    # A stage's own parameters, its annotations unevaluated: one may name a class its module imports only to type it.
    signature = inspect.signature(getattr(fr, name.id), annotation_format=annotationlib.Format.FORWARDREF)
    stray = [f"{name.id}({keyword.arg}=)" for keyword in call.keywords if keyword.arg not in signature.parameters]
    shown = [arg for arg in call.args if not (isinstance(arg, ast.Constant) and arg.value is Ellipsis)]
    return stray + [f"{name.id}({ast.unparse(arg)})" for arg in shown]


def test_every_stage_marker_and_parameter_a_heading_names_exists() -> None:
    headings = re.findall(r"^### (.+)$", _README, re.MULTILINE)
    assert headings
    missing = [name for heading in headings for token in re.findall(r"`([^`]+)`", heading) for name in _unknown(token)]
    assert missing == []
