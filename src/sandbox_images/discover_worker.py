"""One repository start directory or one adapter module. Never execute a discovered suite."""
import importlib
import json
import os
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, "/opt/issue-agent")
from _issue_agent_runtime.scope import ROOT, Unreproducible, approved, configure, digest, identities, load, read_plan

REPORT = int(sys.argv[1])
os.set_inheritable(REPORT, False)


def emit(**facts):
    view = memoryview((json.dumps(facts, separators=(",", ":")) + "\n").encode("ascii"))
    while view:
        view = view[os.write(REPORT, view):]


def problem(exc, stage):
    info = {}
    if isinstance(exc, unittest.SkipTest):
        code = "skipped"
    elif isinstance(exc, SyntaxError):
        code = "SYNTAX_ERROR"
    elif isinstance(exc, ModuleNotFoundError):
        code = "DEPENDENCY_MISSING"
        name = str(exc.name).split(".")[0]
        if re.fullmatch(r"[A-Za-z_]\w{0,127}", name, re.ASCII):
            info["missing"] = name
    elif isinstance(exc, Unreproducible):
        code = "SCOPE_ERROR" if stage == "load" else "ORIGIN_MISMATCH"
    elif isinstance(exc, MemoryError):
        code = "RESOURCE_LIMIT"
    else:
        code = "LOAD_ERROR" if stage == "load" else "IMPORT_ERROR"
    return dict(status=code, stage=stage, **info)


class Repository(unittest.TestLoader):
    """Use unittest's pattern, name and import logic but never recurse outside this job."""

    def __init__(self, job):
        super().__init__()
        self.job = job
        self.start = str(ROOT / job["start_dir"])
        self.modules = {str(ROOT / m["path"]): m for m in job["modules"] if m["method"] == "discover"}

    def _get_module_from_name(self, name):
        try:
            return approved(super()._get_module_from_name(name), self.item["name"], self.item["path"])
        except BaseException as exc:
            self.failure = problem(exc, "import")
            raise

    def _find_test_path(self, full_path, pattern):
        if full_path == self.start:
            return None, True
        if full_path in self.modules:
            self.check(self.modules[full_path], full_path, pattern)
        return None, False

    def check(self, item, full_path=None, pattern=None):
        self.failure = None
        self.item = item
        self.errors.clear()
        path, name = item["path"], item["name"]
        stage = "import"
        try:
            source = digest(path)
            if full_path:
                suite, _ = super()._find_test_path(full_path, pattern)
            else:
                module = load(name, path)
                stage = "load"
                suite = self.loadTestsFromModule(module)
            stage = "load"
            if self.failure or self.errors:
                facts = self.failure or dict(status="LOAD_ERROR", stage=stage)
            else:
                tests = identities(suite, name)
                facts = (dict(status="ready", stage="complete", sha256=source,
                              cases=tests, count=len(tests)) if tests
                         else dict(status="empty", stage="complete"))
        except BaseException as exc:
            facts = self.failure or problem(exc, stage)
        emit(path=path, **facts)

    def run(self):
        job = self.job
        top = job["top_level_dir"]
        configure(top, job.get("extra_root"))
        # A package hook controls its own subtree. Its selections cannot be
        # reconstructed by independently loading each module in a new process.
        package = Path(self.start).relative_to(ROOT / top).parts
        try:
            for depth in range(1, len(package) + 1):
                name = ".".join(package[:depth])
                parent = importlib.import_module(name)
                if getattr(parent, "load_tests", None) is not None:
                    for item in job["modules"]:
                        emit(path=item["path"], status="PACKAGE_SCOPE", stage="load")
                    return
        except BaseException as exc:
            for item in job["modules"]:
                emit(path=item["path"], **problem(exc, "import"))
            return
        if self.modules:
            self.discover(self.start, pattern=job["pattern"], top_level_dir=str(ROOT / top))
        for item in job["modules"]:
            if item["method"] == "explicit":
                self.check(item)


if __name__ == "__main__":
    job = read_plan(sys.argv[2])
    if sys.argv[3] == "repository":
        Repository(job).run()
    else:
        from _issue_agent_runtime.adapters import verify
        verify(job, emit, problem)
    emit(finished=True)
