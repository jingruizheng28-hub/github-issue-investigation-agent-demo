"""Run every offline case twice. Output goes only to stdout."""

import argparse
import asyncio

from .cases import cases
from .harness import EvaluationRunner


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--format", choices=("json", "markdown"), default="markdown")
    args = parser.parse_args()
    report = asyncio.run(EvaluationRunner().run(cases()))
    print(report.json() if args.format == "json" else report.markdown())
    return 0 if all(row.passed for row in report.results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
