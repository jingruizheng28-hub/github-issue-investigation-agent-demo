"""Run a fixed synthetic issue with the production workflow."""

import argparse
import asyncio
import sys

from agent.investigation import investigate
from agent.loop import StopReason
from agent.report import ReportError, ReportValidator
from evaluation.cases import fixture
from tests.investigation_cases import BASELINE, PAGES, SYMBOL


async def run(name, case, output, model=None):
    live = model is not None
    session = fixture(case, name, live=live)
    try:
        result = await investigate(session.task, session.runtime, session.repo,
                                   model if live else session.model,
                                   allow_tests=case.allow_tests and not live)
        validator = ReportValidator(session.task, result)
        report = validator.build()
        print("Synthetic repository | " + ("OpenMinion live request mode" if live else "FakeModel"),
              file=sys.stderr)
        print(validator.json(report) if output == "json" else validator.markdown(report))
        return 0 if report.reason in (StopReason.SUFFICIENT_EVIDENCE, StopReason.NO_USEFUL_ACTION,
                                      StopReason.USER_CLARIFICATION_REQUIRED) else 1
    except ReportError as exc:
        print(f"Report validation failed ({exc.code})", file=sys.stderr)
        return 1
    finally:
        session.runtime.environment.cleanup_workspace(session.task.task_id)


def main():
    cases = {"pagination": PAGES, "symbol": SYMBOL, "baseline": BASELINE}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", choices=cases, default="pagination")
    parser.add_argument("--format", choices=("json", "markdown"), default="markdown")
    args = parser.parse_args()
    return asyncio.run(run(args.fixture, cases[args.fixture], args.format))


if __name__ == "__main__":
    raise SystemExit(main())
