"""Every public function, method and constructor flatread defines has a signature that resolves at run time.

On Python 3.14 annotations are evaluated when read, so a name imported only under ``TYPE_CHECKING`` makes
``inspect.signature`` raise ``NameError``, and with it ``help()``, IDE hovers and anything that builds on signatures.
Each exported name is its public module's (``flatread.Csv``), so the package itself is walked beside its modules.
"""

import dataclasses
import importlib
import inspect
import pkgutil

import flatread


def test_every_public_signature_resolves() -> None:
    unresolved = []
    submodules = pkgutil.iter_modules(flatread.__path__, "flatread.")
    for module in [flatread, *(importlib.import_module(info.name) for info in submodules)]:
        for name in getattr(module, "__all__", ()):
            getattr(module, name)  # a name loaded on its first use is then among the module's own
        for name, value in vars(module).items():
            if name.startswith("_") or getattr(value, "__module__", None) != module.__name__:
                continue
            members = vars(value).items() if inspect.isclass(value) else [(name, value)]
            settings = {field.name for field in dataclasses.fields(value)} if dataclasses.is_dataclass(value) else set()
            for member, routine in members:
                if (member.startswith("_") and member != "__init__") or not inspect.isroutine(routine):
                    continue
                if member in settings:  # a setting's default (Long's key_text) is a value, not a method of the class
                    continue
                try:
                    inspect.signature(routine, eval_str=True)
                except NameError as error:
                    unresolved.append(f"{module.__name__}.{name}.{member}: {error}")
    assert not unresolved, "\n".join(unresolved)
