"""Safe on import and help. No implicit real-mode defaults."""

import argparse
import asyncio
from contextlib import redirect_stderr, redirect_stdout
import json
from pathlib import Path
import sys

from .admission import Target, authorization, preflight
from .safety import Blocked


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's default includes arbitrary caller-provided values.
        self.exit(2, "Invalid arguments. Use --help for this command.\n")


def parser():
    root = Parser(prog="python -m phase2_runtime", allow_abbrev=False,
                  description="PR7 controlled investigation and offline evidence verification")
    sub = root.add_subparsers(dest="command", required=True)
    for name, description in (("check", "Check local versions and manifests only"),
                              ("run", "One approved controlled target using the real A loop")):
        p = sub.add_parser(name, help=description, allow_abbrev=False)
        for flag in ("baseline", "pr6-manifest", "pr7-manifest", "control"):
            p.add_argument("--" + flag, type=Path, required=name == "run")
        if name == "run":
            p.add_argument("--repo-url", required=True)
            p.add_argument("--issue-url", required=True)
            p.add_argument("--commit", help="Full SHA, otherwise verify the one initial HEAD")
            p.add_argument("--allow-tests", action="store_true",
                           help="Permit discovery and registered execution for this task only")
            p.add_argument("--output", type=Path, required=True, help="Existing private record parent")
            p.add_argument("--data-dir", type=Path, required=True, help="Existing empty private B data directory")
    v = sub.add_parser("verify", help="Read one sealed record offline", allow_abbrev=False)
    v.add_argument("directory", type=Path)
    m = sub.add_parser("compare-import", help="Offline comparison of two controlled import runs",
                       allow_abbrev=False)
    m.add_argument("positive", type=Path)
    m.add_argument("negative", type=Path)
    return root


def main(argv=None):
    a = parser().parse_args(argv)
    try:
        if a.command == "check":
            policy = authorization(a.control) if a.control else None
            result = preflight(a.baseline, a.pr6_manifest, a.pr7_manifest, policy)
            code = 2 if result["gaps"] else 0
        elif a.command == "compare-import":
            from .verification import compare_import
            result = compare_import(a.positive, a.negative)
            code = 0
        else:
            if a.command == "verify":
                from .verification import verify
                result = verify(a.directory)
            else:
                from .runner import run
                # The standalone CLI exports only PR7's scoped result. Avoid
                # relaying library console diagnostics or arbitrary exceptions.
                with redirect_stderr(None), redirect_stdout(None):
                    result = asyncio.run(run(
                        Target(a.repo_url, a.issue_url, a.commit, a.allow_tests), control_file=a.control,
                        baseline=a.baseline, pr6_manifest=a.pr6_manifest, pr7_manifest=a.pr7_manifest,
                        output=a.output, data_dir=a.data_dir))
            code = {"consistent": 0, "incomplete": 3, "inconsistent": 4}[result["outcome"]]
    except (KeyboardInterrupt, asyncio.CancelledError):
        result, code = {"status": "interrupted"}, 130
    except Blocked as exc:
        result = {"status": "blocked", "reason": str(exc)}
        code = 4 if a.command in ("verify", "compare-import") else 2
    except ImportError:
        result, code = {"status": "blocked", "reason": "missing_dependency"}, 2
    except Exception:
        result = {"status": "error", "reason": "invalid_or_incomplete_record" if
                  a.command in ("verify", "compare-import") else "configuration_or_io_error"}
        code = 4 if a.command in ("verify", "compare-import") else 2
    print(json.dumps(result, sort_keys=True, ensure_ascii=True, allow_nan=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
