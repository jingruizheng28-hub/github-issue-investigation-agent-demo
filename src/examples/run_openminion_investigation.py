"""Opt-in billable OpenMinion investigation over the synthetic pagination fixture."""

import argparse
import asyncio
import os
import sys

from agent.openminion_adapter import OpenMinionAdapter
from examples.run_fake_investigation import run
from tests.investigation_cases import PAGES


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Authorize up to eight provider calls")
    parser.add_argument("--format", choices=("json", "markdown"), default="markdown")
    args = parser.parse_args()
    if not args.live or not os.environ.get("CORTENSOR_API_KEY", "").strip():
        print("Live mode requires --live and CORTENSOR_API_KEY. No request sent.", file=sys.stderr)
        return 2
    return asyncio.run(run("pagination", PAGES, args.format, model=OpenMinionAdapter()))


if __name__ == "__main__":
    raise SystemExit(main())
