"""The package's names: the markers load with it, each stage on its first use, and every exported name is its own."""

import importlib
import inspect
import subprocess
import sys

import pytest

import flatread as fr
from flatread import fields


def test_a_module_naming_markers_alone_imports_no_polars_and_a_stage_s_first_use_does() -> None:
    code = (
        "import sys, flatread as fr, flatread.fields\n"
        "fr.Label, fr.Format, fr.Numbered\n"
        "assert 'polars' not in sys.modules, 'a marker loaded polars'\n"
        "fr.Csv\n"
        "assert 'polars' in sys.modules\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)  # noqa: S603 (this interpreter, on this file's code)


def test_every_exported_name_is_its_defining_module_s() -> None:
    markers = set(fields.__all__)
    assert set(fr.__all__) == markers | fr._WHERE.keys()
    for name in fr.__all__:
        module = fields if name in markers else importlib.import_module(fr._WHERE[name])
        assert getattr(fr, name) is getattr(module, name), name


def test_a_stage_takes_its_settings_by_keyword_but_a_lone_required_one() -> None:
    for name in fr._WHERE.keys() - {"Reader", "stream_zip"}:
        parameters = inspect.signature(getattr(fr, name)).parameters.values()
        required = [p.name for p in parameters if p.default is p.empty]
        positional = [p.name for p in parameters if p.kind is not p.KEYWORD_ONLY]
        assert positional == (required if len(required) == 1 else []), name


def test_a_name_the_package_lacks_is_an_attribute_error_and_dir_lists_every_stage() -> None:
    with pytest.raises(AttributeError, match=r"^module 'flatread' has no attribute 'Nope'$"):
        fr.Nope  # noqa: B018 (the attribute lookup is the test)
    assert set(fr.__all__) <= set(dir(fr))
