"""Crash a dedicated test process only after the trusted worker and its child are live."""
import os
import sys
from pathlib import Path
from unittest.mock import patch

from environment.config import WorkspaceConfig
from environment.sandbox import RUN_TESTS, ExecutionPlan, Sandbox
from environment.sandbox.protocol import Transcript

from .fixtures import WAIT
from .support import WorkspaceManager, prepare


def main(root):
    manager = WorkspaceManager(WorkspaceConfig(root / "application"))
    prepare(manager, root / "interrupted", "interrupted", {"sample.py": WAIT})
    sandbox = Sandbox(manager)
    consume = Transcript.consume

    def interrupt(report, line, stamp):
        consume(report, line, stamp)
        if b"fixture-active" in report.output.out:
            os._exit(73)

    with patch.object(Transcript, "consume", interrupt):
        sandbox.execute("interrupted", RUN_TESTS, sandbox.images["general"].image_id,
                        ExecutionPlan(("sample",), "interrupted_group"), 15)
    raise AssertionError("Worker did not reach the interruption point")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
