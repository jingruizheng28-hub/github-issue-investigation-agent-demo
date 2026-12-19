"""Offline PR6 tests. Docker is used only with --suite docker, boundaries or all."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import platform
import sys
import tempfile
import time
import traceback
import unittest


def utc():
    return datetime.now(timezone.utc).isoformat()


def versions():
    result = {}
    for folder in ("environment", "tests/exploration", "sandbox_images"):
        for path in sorted(Path(folder).rglob("*.py")):
            result[path.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def imports():
    """Identify the actual imported files, without leaking host paths."""
    root = Path.cwd().resolve()
    result = {}
    for name, module in tuple(sys.modules.items()):
        if name.split(".")[0] not in ("agent", "shared", "environment", "tests"):
            continue
        filename = getattr(module, "__file__", None)
        if filename:
            path = Path(filename).resolve()
            result[name] = dict(file=path.relative_to(root).as_posix(),
                                sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    return result


def selected(suite):
    """Snapshot IDs before unittest discards completed nested suites."""
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from selected(test)
        else:
            yield test


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=["unit", "docker", "boundaries", "regression", "all"],
                        default="unit")
    parser.add_argument("--only", metavar="NN", nargs="+", help="R6 numbers, for example 01 02")
    parser.add_argument("--evidence", type=Path, help="write new JSON only, never overwrite")
    args = parser.parse_args()
    if args.only and any(n not in [f"{i:02}" for i in range(1, 13)] for n in args.only):
        parser.error("R6 number out of range")
    if args.evidence and (args.evidence.exists() or not args.evidence.parent.is_dir()):
        parser.error("Use an unused file in an existing directory")
    if Path.cwd().resolve() != Path(__file__).resolve().parents[2]:
        parser.error("Run from the project root")
    # PR5's CLI rejects reports under the program tree. Use the operator's
    # separate evidence directory for regression-only disposable fixtures.
    scratch = args.evidence.resolve().parent if args.evidence else Path.cwd()
    if args.suite in ("regression", "all") and scratch.is_relative_to(Path.cwd().resolve()):
        parser.error("For regressions, use --evidence with a new file outside the program tree")
    tempfile.tempdir = str(scratch if args.suite in ("regression", "all") else Path.cwd())
    from .support import OBSERVATIONS, Interrupted, RealCase
    from environment.exploration import ExplorationError
    from environment.sandbox.model import Fault

    runs = []
    entered = Counter()
    start = utc()
    start_wall = time.monotonic()

    class Result(unittest.TestResult):
        def startTest(self, test):
            super().startTest(test)
            self.since = time.monotonic()
            self.current = test
            self.body = False
            original = test._callTestMethod

            def invoke(method):
                self.body = True
                return original(method)

            test._callTestMethod = invoke
            self.original = original

        def stopTest(self, test):
            test._callTestMethod = self.original
            if self.body:
                entered[test.id()] += 1
            # unittest can report a failure before running cleanups.
            if runs and OBSERVATIONS:
                runs[-1]["observations"].extend(OBSERVATIONS)
                OBSERVATIONS.clear()
            if isinstance(sys.exception(), KeyboardInterrupt):
                self.interrupted = test
            self.current = None
            super().stopTest(test)

        def record(self, test, outcome, err=None):
            data = dict(name=test.id(), status=outcome,
                        elapsed_ms=round((time.monotonic() - getattr(self, "since", start_wall)) * 1000),
                        observations=OBSERVATIONS.copy())
            if isinstance(test, RealCase):
                data["phase"] = test.stage
                if err is not None:
                    self.stop()
            OBSERVATIONS.clear()
            if err is not None:
                kind, value, trace = err
                data.update(exception=kind.__name__, frames=[
                    f"{Path(t.filename).name}:{t.lineno} {t.name}" for t in traceback.extract_tb(trace)
                ][-10:])
                if isinstance(value, (ExplorationError, Fault)):
                    data.update(code=value.code, stage=getattr(value, "stage", None))
            runs.append(data)
            if outcome != "passed" or args.suite != "regression":
                print(json.dumps({k: v for k, v in data.items() if k != "observations"}), flush=True)

        def addSuccess(self, test):
            self.record(test, "passed")

        def addFailure(self, test, err):
            self.failures.append((test, "failure"))
            self.record(test, "failed", err)

        def addError(self, test, err):
            self.errors.append((test, "error"))
            self.record(test, "interrupted" if err[0] is Interrupted else "error", err)

        def addSkip(self, test, reason):
            super().addSkip(test, reason)
            self.record(test, "skipped")

        def addSubTest(self, test, subtest, err):
            if err is not None:
                self.addFailure(test, err)

    loader = unittest.TestLoader()
    names = []
    if args.suite in ("unit", "all"):
        names.extend("tests.exploration." + name for name in
                     ("test_policy", "test_fields", "test_dispatch", "test_interruption"))
    if args.suite in ("docker", "all"):
        names.append("tests.exploration.docker")
    if args.suite in ("docker", "boundaries", "all"):
        names.append("tests.exploration.boundaries")
    if args.suite in ("regression", "all"):
        from .regression import TARGETS
        names.extend(TARGETS)
    if args.only:
        loader.testNamePatterns = [f"*test_R6_{n}_*" for n in args.only]
    suite = loader.loadTestsFromNames(names)
    cases = list(selected(suite))
    if not cases:
        parser.error("No tests selected")
    if args.suite in ("unit", "regression") and any(isinstance(t, RealCase) for t in cases):
        parser.error("Offline selection includes an opt-in case")
    planned = [t.id() for t in cases]
    report = dict(suite=args.suite, only=args.only, python=platform.python_version(),
                  platform="Windows" if sys.platform == "win32" else platform.system(),
                  start=start, files=versions(), tests=runs)
    result = Result()
    try:
        suite.run(result)
    except KeyboardInterrupt:
        result.stop()
        current = getattr(result, "interrupted", None) or getattr(result, "current", None)
        runs.append(dict(name=current.id() if current else "suite", status="interrupted",
                         phase=getattr(current, "stage", "runner"), observations=OBSERVATIONS.copy()))
        OBSERVATIONS.clear()
    unexecuted = []
    for name in planned:
        if entered[name]:
            entered[name] -= 1
        else:
            unexecuted.append(name)
    first = next((row for row in runs if row["status"] in ("failed", "error", "interrupted")), None)
    interrupted = any(row["status"] == "interrupted" for row in runs)
    ok = result.wasSuccessful() and not result.shouldStop and not unexecuted
    exit_code = 130 if interrupted else int(not ok)
    report.update(exit_code=exit_code, unexecuted=unexecuted,
                  first_failure=({k: v for k, v in first.items() if k not in ("frames", "observations")}
                                 if first else None))
    report.update(finish=utc(), imports=imports(), summary=dict(
        planned=len(planned), run=result.testsRun, unexecuted=len(unexecuted),
        failures=len(result.failures), errors=len(result.errors),
        skipped=len(result.skipped), stopped=result.shouldStop, ok=ok))
    print(json.dumps({**report["summary"], "exit_code": exit_code}))
    if unexecuted:
        print(json.dumps(dict(first_failure=report["first_failure"], unexecuted=unexecuted)))
    if args.evidence:
        with args.evidence.open("x", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
            f.write("\n")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
