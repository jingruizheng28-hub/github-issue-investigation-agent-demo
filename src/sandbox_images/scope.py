"""Trusted import context and replay identity, shared by discovery and execution workers."""
import hashlib
import importlib
import json
import os
import re
import sys
import unittest
from pathlib import Path

ROOT = Path("/workspace")


class Unreproducible(Exception):
    pass


def read_plan(fd):
    with os.fdopen(int(fd), "rb") as stream:
        return json.load(stream)


def configure(top, extra=None):
    for name in (".", extra, top):
        if name is not None:
            path = str(ROOT / name)
            if path in sys.path:
                sys.path.remove(path)
            sys.path.insert(0, path)


def digest(relative):
    path = ROOT / relative
    if path.resolve(strict=True) != path or not path.is_relative_to(ROOT):
        raise Unreproducible
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def approved(module, name, path):
    expected = ROOT / path
    if (module.__name__ != name or module.__spec__.name != name
            or Path(module.__file__).resolve() != expected
            or Path(module.__spec__.origin).resolve() != expected):
        raise Unreproducible
    return module


def load(name, path):
    return approved(importlib.import_module(name), name, path)


def cases(suite):
    # A hook may select cases, but it must hand them back in plain suites.
    # A TestSuite subclass can enumerate one scope and run another. Check
    # nested suites and instance overrides before consulting their iterator.
    if (type(suite) is not unittest.TestSuite or type(suite._tests) is not list
            or vars(suite).keys() & {"run", "__iter__", "__call__", "countTestCases"}):
        raise Unreproducible
    for case in suite:
        if isinstance(case, unittest.TestSuite):
            yield from cases(case)
        else:
            yield case


def identities(suite, name):
    # Refuse synthetic failures, foreign types, unstable IDs and dynamic suite wrappers.
    names = []
    size = 0
    for case in cases(suite):
        if not isinstance(case, unittest.TestCase) or type(case).__module__ != name:
            raise Unreproducible
        expected = ".".join((name, type(case).__qualname__, case._testMethodName))
        if (len(expected) > 512 or not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+", expected, re.ASCII)
                or case.id() != expected):
            raise Unreproducible
        names.append(expected)
        size += len(expected) + 3
        if size > 240 * 1024:
            raise Unreproducible
    if len(names) != suite.countTestCases():
        raise Unreproducible
    return names


def replay(plan):
    path = plan["relative_path"]
    if digest(path) != plan["source_hash"]:
        raise Unreproducible
    if plan["execution_type"] == "builtin_template":
        from .adapters import template_suite
        return template_suite(plan)
    if plan["execution_type"] != "repository_module":
        raise Unreproducible
    name, = plan["modules"]
    configure(plan["import_root"], plan["extra_root"])
    module = load(name, path)
    loader = unittest.TestLoader()
    pattern = "test*.py" if Path(path).name.startswith("test") else None
    suite = loader.loadTestsFromModule(module, pattern=pattern)
    if loader.errors or identities(suite, name) != plan["selected_case_ids"]:
        raise Unreproducible
    return suite
