"""One isolated unittest process for one explicit discovery or group plan."""
import errno
import importlib
import json
import os
import sys
import unittest
from pathlib import Path

if __package__:
    from .redaction import line
else:
    sys.path.insert(0, "/opt/issue-agent")
    from _issue_agent_runtime.redaction import line


def report(kind, **facts):
    payload = json.dumps({"kind": kind, **facts}, ensure_ascii=True) + "\n"
    view = memoryview(payload.encode())
    while view:
        view = view[os.write(REPORT, view):]


def safe_text(value):
    return line(str(value))[:512]


def location(err):
    stage, path = "test", ""
    trace = err[2]
    while trace:
        code = trace.tb_frame.f_code
        if code.co_name in ("setUp", "tearDown", "setUpClass", "tearDownClass",
                            "setUpModule", "tearDownModule", "_callCleanup"):
            stage = code.co_name
        if code.co_filename.startswith("/workspace/"):
            path = f"{code.co_filename[11:]}:{trace.tb_lineno}"
        trace = trace.tb_next
    return f"{stage} {path}".strip()


def issue(exc):
    if isinstance(exc, ImportError):
        return "DEPENDENCY_MISSING"
    if isinstance(exc, MemoryError) or (
        isinstance(exc, OSError) and exc.errno in (
            errno.ENOSPC, errno.ENOMEM, errno.EAGAIN, errno.EMFILE,
            errno.ENFILE, errno.EDQUOT, errno.EFBIG,
        )
    ):
        return "RESOURCE_LIMIT"
    return "RUNNER_ERROR"


def cases(suite):
    for case in suite:
        if isinstance(case, unittest.TestSuite):
            yield from cases(case)
        else:
            yield case


class Results(unittest.TestResult):
    """One terminal record per invocation. Emit first failure before teardown."""

    def __init__(self, scoped):
        super().__init__()
        self.scoped = scoped
        self.counts = dict(ran=0, passed=0, failures=0, errors=0, skipped=0,
                           expected_failures=0, unexpected_successes=0,
                           subtests_passed=0, subtests_skipped=0, partial=0, fixtures_skipped=0)
        self.active = None
        self.error = None
        self.details = 0
        self.clipped = False

    def text(self, value):
        value = line(str(value))
        if len(value) > 512:
            self.clipped = True
        return value[:512]

    def identity(self, test):
        cls = type(test)
        name = f"{cls.__module__}.{cls.__qualname__}.{test._testMethodName}"
        if len(name) > 512 or test.id() != name:
            self.error = "SCOPE_CHANGED"
        return name[:513]

    def startTest(self, test):
        super().startTest(test)
        if self.active is not None:
            self.error = "SCOPE_CHANGED"
        self.active = test
        self.sub_skips = self.sub_passes = 0
        self.outcome = None
        self.reasons = {}
        self.counts["ran"] = self.testsRun
        if self.scoped:
            self.name = self.identity(test)
            report("start_test", test=self.name)
        report("progress", **self.counts)

    def stopTest(self, test):
        if self.outcome is None and self.sub_skips:
            self.outcome = "partial" if self.sub_passes else "skipped"
            self.counts[self.outcome] += 1
        if self.scoped:
            if self.active is not test or self.identity(test) != self.name:
                self.error = "SCOPE_CHANGED"
            primary = self.outcome or "unknown"
            parts = [self.reasons[k] for k in ("failures", "errors", "skipped", "subtests_skipped",
                                              "expected_failures", "unexpected_successes")
                     if k in self.reasons]
            if len(parts) > 1 and sum(map(len, parts)) > 500:
                # The full first assertion is already recorded independently.
                self.clipped = True
            reason = self.text(" | ".join(parts))
            report("terminal", test=self.name, ordinal=self.testsRun, category=primary,
                   reason=reason, sub_pass=self.sub_passes, sub_skip=self.sub_skips,
                   clipped=self.clipped)
        self.active = None
        super().stopTest(test)
        report("progress", **self.counts)

    def addSuccess(self, test):
        if self.active is not test or self.outcome is not None or self.sub_skips:
            self.error = "RUNNER_ERROR"
            return
        self.outcome = "passed"
        self.counts["passed"] += 1

    def record(self, key, test, reason, where=""):
        detail = self.text(reason)
        message = self.text(f"{where} {detail}".strip())
        if self.active is None:
            if self.scoped:
                if not isinstance(test, unittest.suite._ErrorHolder) or key not in ("errors", "fixtures_skipped"):
                    self.error = "SCOPE_CHANGED"
                else:
                    setup = test.id().startswith(("setUpClass (", "setUpModule ("))
                    report("setup_blocked" if setup else "fixture_end", fixture=self.text(test.id()),
                           category=key, reason=message, clipped=self.clipped)
            self.counts[key] += 1
        else:
            if self.scoped and (test is not self.active and getattr(test, "test_case", None) is not self.active
                                or self.identity(self.active) != self.name):
                self.error = "SCOPE_CHANGED"
            if key == "failures" and key not in self.reasons and self.scoped:
                if self.error != "SCOPE_CHANGED":
                    report("assertion", test=self.name, ordinal=self.testsRun,
                           reason=message, clipped=self.clipped)
            self.reasons.setdefault(key, message)
            if key == "subtests_skipped":
                self.counts[key] += 1
            elif (self.outcome is None or key == "failures"
                  or key == "errors" and self.outcome != "failures"):
                if self.outcome:
                    self.counts[self.outcome] -= 1
                self.outcome = key
                self.counts[key] += 1
        if not self.scoped:
            report("progress", **self.counts)
        if self.details < 16:
            report("detail", category=key, test=self.text(test.id()), reason=detail)
            self.details += 1
        else:
            self.clipped = True

    def addFailure(self, test, err):
        if not issubclass(err[0], AssertionError):
            self.addError(test, err)
            return
        self.record("failures", test, err[1], location(err))

    def addError(self, test, err):
        exc = err[1]
        code = issue(exc)
        if code in ("RESOURCE_LIMIT", "DEPENDENCY_MISSING"):
            self.error = code
        reason = type(exc).__name__
        if isinstance(exc, OSError) and exc.errno in errno.errorcode:
            reason += " " + errno.errorcode[exc.errno]
        self.record("errors", test, f"{reason}: {exc}", location(err))

    def addSubTest(self, test, subtest, err):
        if err is None:
            self.sub_passes += 1
            self.counts["subtests_passed"] += 1
        elif issubclass(err[0], test.failureException):
            self.addFailure(subtest, err)
        else:
            self.addError(subtest, err)

    def addSkip(self, test, reason):
        if self.active is None:
            self.record("fixtures_skipped", test, reason)
        elif test is self.active:
            self.record("skipped", test, reason)
        else:
            self.sub_skips += 1
            self.record("subtests_skipped", test, reason)

    def addExpectedFailure(self, test, err):
        self.record("expected_failures", test, err[1], location(err))

    def addUnexpectedSuccess(self, test):
        self.record("unexpected_successes", test, "unexpected success")


def main():
    scoped = MODULES[:1] == ["--plan-v4"]
    if scoped:
        sys.path.insert(0, "/opt/issue-agent")
        from _issue_agent_runtime.scope import Unreproducible, read_plan, replay
    else:
        sys.path.insert(0, "/workspace")
    suite = unittest.TestSuite()
    problems = []
    skipped_modules = []
    if scoped:
        try:
            suite = replay(read_plan(MODULES[1]))
        except Unreproducible:
            problems.append({"code": "SCOPE_CHANGED", "type": "Unreproducible"})
        except BaseException as exc:
            problems.append({"code": issue(exc), "type": type(exc).__name__})
    for name in (() if scoped else MODULES):
        try:
            module = importlib.import_module(name)
            expected = Path("/workspace", *name.split(".")).with_suffix(".py")
            if Path(module.__file__).resolve() != expected:
                raise ValueError("unexpected import origin")
            loader = unittest.TestLoader()
            loaded = loader.loadTestsFromModule(module)
            if loader.errors:
                raise RuntimeError("load_tests failed")
            suite.addTest(loaded)
        except unittest.SkipTest:
            skipped_modules.append(name)
        except BaseException as exc:
            problems.append({"module": name, "code": issue(exc), "type": type(exc).__name__})
    count = 0
    for case in cases(suite):
        if count < 100:
            report("case", test=safe_text(case.id()))
        count += 1
    report("loaded", discovered=count, load_issues=problems, ids_truncated=count > 100,
           skipped_modules=skipped_modules)
    if problems:
        report("done", error=problems[0]["code"])
        return 2
    if OPERATION == "DISCOVER":
        report("done", error=None)
        return 0
    if OPERATION != "RUN_TESTS":
        raise ValueError("unregistered operation")
    result = Results(scoped)
    suite.run(result)
    report("done", error=result.error, clipped=result.clipped, **result.counts)
    if result.error:
        return 2
    return int(any(result.counts[k] for k in ("failures", "errors", "unexpected_successes")))


if __name__ == "__main__":
    REPORT = int(sys.argv[1])
    os.set_inheritable(REPORT, False)
    OPERATION, *MODULES = sys.argv[2:]
    try:
        code = main()
    except BaseException as error:
        report("done", error=issue(error))
        code = 2
    sys.exit(code)
