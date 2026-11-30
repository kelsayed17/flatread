"""The package's names: the markers load with it, each stage on its first use, and every exported name is its own."""

import dataclasses
import importlib
import inspect
import pickle
import pydoc
import re
import struct
import subprocess
import sys
import typing
from pathlib import Path

import msgspec
import pytest

import flatread as fr
from flatread import fields
from flatread.errors import LayoutError, ReadError

if typing.TYPE_CHECKING:
    from collections.abc import Callable


def test_a_module_naming_markers_alone_imports_no_polars_and_a_stage_s_first_use_does() -> None:
    code = (
        "import sys, flatread as fr, flatread.fields\n"
        "fr.Label, fr.Format, fr.Numbered\n"
        "assert 'polars' not in sys.modules, 'a marker loaded polars'\n"
        "fr.Csv\n"
        "assert 'polars' in sys.modules\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)  # noqa: S603 (this interpreter, on this file's code)


def test_flatread_extend_loads_no_parser_and_its_html_helpers_load_on_their_first_use() -> None:
    code = (
        "import sys, flatread as fr, flatread.extend as fx\n"
        "parsers = {'lxml', 'scrapling', 'pdfminer', 'xlrd'}\n"
        "[getattr(fr, name) for name in fr.__all__], fx.Root, fx.Element\n"
        "assert not parsers & {name.partition('.')[0] for name in sys.modules}, 'extend loaded a parser'\n"
        "fx.cell_text\n"
        "assert {'lxml', 'scrapling'} <= {name.partition('.')[0] for name in sys.modules}\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)  # noqa: S603 (this interpreter, on this file's code)


def test_a_reader_built_loads_no_parser_but_an_xml_stage_s_lxml() -> None:
    # Every format loads its extra's parser as a body of it is read, but Xml and XmlRecords, which load lxml as they
    # are built: an XmlRecords' reader compiles its paths by it.
    code = (
        "import sys, msgspec, flatread as fr\n"
        "class Row(msgspec.Struct):\n"
        "    a: str\n"
        "class Records:\n"
        "    def records(self, lines, layout, read):\n"
        "        return []\n"
        "def loaded():\n"
        "    return {'lxml', 'scrapling', 'pdfminer', 'xlrd'} & {name.partition('.')[0] for name in sys.modules}\n"
        "fr.Reader(Row, fr.Html()), fr.Reader(Row, fr.HtmlRecords('div')), fr.Reader(Row, fr.Pdf(Records()))\n"
        "fr.Reader(Row, fr.Sheet())\n"
        "assert not loaded(), f'a reader built loaded {loaded()}'\n"
        "fr.Xml(root='t', record='r')\n"
        "assert loaded() == {'lxml'}\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)  # noqa: S603 (this interpreter, on this file's code)


class _Row(msgspec.Struct, frozen=True, gc=False):
    a: str


class _NoRecords:
    def records(self, lines: object, layout: object, read: object) -> list[dict[str, str]]:
        del lines, layout, read
        return []


@pytest.mark.parametrize(
    ("build", "missing", "says"),
    [
        (lambda: fr.Xml(root="t", record="r"), "lxml", "Xml reads XML through lxml: install flatread[xml]"),
        (
            lambda: fr.XmlRecords(root="t", record="r"),
            "lxml",
            "XmlRecords reads XML through lxml: install flatread[xml]",
        ),
        (fr.Html, "scrapling", "Html reads HTML through scrapling and lxml: install flatread[html]"),
        (
            lambda: fr.HtmlRecords("div"),
            "lxml",
            "HtmlRecords reads HTML through scrapling and lxml: install flatread[html]",
        ),
        (lambda: fr.Pdf(_NoRecords()), "pdfminer", "Pdf reads PDF through pdfminer: install flatread[pdf]"),
    ],
    ids=["Xml", "XmlRecords", "Html", "HtmlRecords", "Pdf"],
)
def test_a_stage_built_without_its_extra_raises_naming_it(
    build: Callable[[], object], missing: str, says: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Until 2026-11-29 the import's own ModuleNotFoundError escaped, naming the module alone: an Html's or a Pdf's
    # at the first read.
    monkeypatch.setitem(sys.modules, missing, None)  # importlib finds no such module, as where it is not installed
    with pytest.raises(LayoutError, match=f"^{re.escape(says)}$"):
        build()


@pytest.mark.parametrize(("bof", "version"), [(0x0209, "BIFF3"), (0x0409, "BIFF4")], ids=["BIFF3", "BIFF4"])
@pytest.mark.parametrize(
    "sheet", [fr.Sheet(), fr.Sheet(sheet=re.compile(".*"), every=True)], ids=["a sheet", "every sheet"]
)
def test_a_biff3_or_biff4_body_read_without_the_excel_extra_raises_naming_it(
    bof: int, version: str, sheet: fr.Sheet, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only the body says it needs xlrd, so its read is refused, where the import's ModuleNotFoundError escaped.
    monkeypatch.setitem(sys.modules, "xlrd", None)
    says = f"a {version} workbook reads through xlrd: install flatread[excel]"
    with pytest.raises(ReadError, match=f"^{re.escape(says)}$"):
        fr.Reader(_Row, sheet).rows(struct.pack("<HHHHH", bof, 6, 0, 0x10, 0))  # its BOF record, all a read looks at


def test_every_name_extend_exports_is_its_defining_module_s() -> None:
    from flatread import _html, _markup, extend  # noqa: PLC0415 (the modules whose names it exports)

    for name in extend._HTML:
        assert getattr(extend, name) is getattr(_html, name), name
        assert getattr(extend, name).__doc__, name
    assert extend.Root is _markup.Root
    assert set(extend.__all__) <= set(dir(extend))
    with pytest.raises(AttributeError, match=r"^module 'flatread.extend' has no attribute 'Nope'$"):
        extend.Nope  # noqa: B018 (the attribute lookup is the test)


def test_every_exported_name_is_its_defining_module_s() -> None:
    markers = set(fields.__all__)
    assert set(fr.__all__) == markers | fr._WHERE.keys()
    for name in fr.__all__:
        module = fields if name in markers else importlib.import_module(fr._WHERE[name])
        assert getattr(fr, name) is getattr(module, name), name


def test_every_exported_name_is_shown_and_pickled_as_the_public_module_s_that_exports_it() -> None:
    from flatread import errors, extend  # noqa: PLC0415 (the public modules beside flatread and its fields)

    for module in (fields, errors, extend):
        for name in module.__all__:
            if not isinstance(value := getattr(module, name), typing.TypeAliasType):  # an alias keeps its own
                assert value.__module__ == module.__name__, name
    for name in fr._WHERE:
        assert getattr(fr, name).__module__ == "flatread", name
    shown = pydoc.plain(pydoc.render_doc(fr.Csv))
    assert shown.startswith("Python Library Documentation: class Csv in module flatread\n"), shown
    for public in (fr, extend):
        assert "flatread._" not in pydoc.plain(pydoc.render_doc(public)), public.__name__
    with pytest.raises(OSError, match=r"^source code not available$"):
        inspect.getsource(extend.Stream)  # its first line is a line of the module defining it: no wrong source
    assert pickle.dumps(fr.Csv()).count(b"flatread") == 1  # the stage pickled by its public path alone
    trailer = fr.Trailer(re.compile("^END"))
    assert pickle.loads(pickle.dumps(trailer)) == trailer  # noqa: S301 (a stage of its own)


def test_a_stage_takes_its_settings_by_keyword_but_a_lone_required_one() -> None:
    for name in fr._WHERE.keys() - {"Reader", "stream_zip"}:
        parameters = inspect.signature(getattr(fr, name)).parameters.values()
        required = [p.name for p in parameters if p.default is p.empty]
        positional = [p.name for p in parameters if p.kind is not p.KEYWORD_ONLY]
        assert positional == (required if len(required) == 1 else []), name


def test_a_marker_is_a_frozen_dataclass_taking_its_settings_by_keyword_but_a_lone_required_one() -> None:
    for name in fields.__all__:
        marker = getattr(fields, name)
        assert dataclasses.is_dataclass(marker), name
        assert (marker.__dataclass_params__.frozen, "__slots__" in vars(marker)) == (True, True), name
        parameters = inspect.signature(marker).parameters.values()
        required = [p.name for p in parameters if p.default is p.empty]
        positional = [p.name for p in parameters if p.kind is not p.KEYWORD_ONLY]
        assert positional == (required if len(required) == 1 or marker is fields.Span else []), name
    # A marker equals a marker of its kind and settings alone.
    assert fields.Link() != ()
    assert fields.Span(0, 4) != (0, 4)


def test_a_marker_built_from_lists_holds_them_as_tuples_and_hashes() -> None:
    """Each setting given as a list is held as a tuple, which the reader refuses where its annotation admits none."""
    for name in fields.__all__:
        marker = getattr(fields, name)
        settings = [field.name for field in dataclasses.fields(marker)]
        listed = marker(**{setting: ["x"] for setting in settings})
        assert [getattr(listed, setting) for setting in settings] == [("x",)] * len(settings), name
        assert hash(listed) == hash(marker(**dict.fromkeys(settings, ("x",)))), name


def test_a_name_the_package_lacks_is_an_attribute_error_and_dir_lists_every_stage() -> None:
    with pytest.raises(AttributeError, match=r"^module 'flatread' has no attribute 'Nope'$"):
        fr.Nope  # noqa: B018 (the attribute lookup is the test)
    assert set(fr.__all__) <= set(dir(fr))


def test_a_sheet_of_an_xlsx_or_an_xls_reads_with_no_xlrd_and_a_biff3_one_loads_it() -> None:
    """The native core reads an .xlsx and an .xls: the excel extra, xlrd, serves BIFF3 and BIFF4 alone."""
    code = (
        "import io, sys\n"
        "from pathlib import Path\n"
        "import flatread as fr\n"
        "from flatread import extend as fx\n"
        "for name in sys.argv[1:3]:\n"
        "    body = Path(name).read_bytes()\n"
        "    assert fr.Sheet(sheet=0).grid(io.BytesIO(body), fx.ReadContext(body=body)).height, name\n"
        "assert 'xlrd' not in sys.modules, 'a workbook of no BIFF3 or BIFF4 loaded xlrd'\n"
        "body = Path(sys.argv[3]).read_bytes()\n"  # its gaps #N/A error cells
        "read = fx.ReadContext(body=body, null_values=frozenset({'#N/A'}))\n"
        "assert fr.Sheet(sheet=0).grid(io.BytesIO(body), read).height\n"
        "assert 'xlrd' in sys.modules\n"
    )
    fixtures = Path(__file__).parent / "fixtures"
    names = ["eia_wpsr_errata.xlsx", "eia_ngsstats.xls", "philadelphia_fed_spf_error_statistics_cpi.xls"]
    paths = [str(fixtures / name) for name in names]
    subprocess.run([sys.executable, "-c", code, *paths], check=True)  # noqa: S603 (this interpreter, on this file's code)
