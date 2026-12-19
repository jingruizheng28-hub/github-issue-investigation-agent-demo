# Phase 2 batch 1

## One model turn

Use Python 3.12 with the pinned requirements. Run from the project root.

```powershell
python -m unittest tests.test_openminion_adapter tests.test_orchestrator -v
python -m unittest discover -v
```

For one billable live request, supply CORTENSOR_API_KEY through the process
environment using your secret manager. The example sends a synthetic public
issue and a single example test description. It never opens a workspace or runs
the proposed test.

```powershell
python -m examples.investigation_turn
```

Exit 0 indicates a normalized model response, 1 a model failure, and 2 missing
configuration. The model may answer in text or propose one registered test.
Offline tests exercise OpenMinion with its transport patched. They cannot
establish provider availability or live inference quality.

For an existing READY session, the application entry point is asynchronous.

```python
from agent.openminion_adapter import OpenMinionAdapter
from agent.orchestrator import InvestigationOrchestrator

async def first_turn(task):
    return await InvestigationOrchestrator(OpenMinionAdapter()).investigate(task)
```

The adapter uses OpenMinion 0.1.9's exported modules.llm.LLMCTL client.
The SDK's Cortensor Portal preset uses the openai transport, the fixed
https://api.cortensor.app/v1 endpoint and oss-20b. The higher-level Agent
demos register executable Python tools. This entry point supplies ToolSpec
schemas only. No callable is bound. Any future execution must go back through
Runtime authorization. The request includes issue text, repository identity,
commit and public catalog fields. Use only approved public data.

BudgetState charges attempts before dispatch, including failed requests.
The limit is eight per task. Each request gets at most 1500 output tokens
and 30 seconds within usable time, leaving 20 seconds for finalization.
The input token target remains advisory. A whole second must remain for the
SDK timeout. SDK retries are disabled. The caller enforces an async deadline
and discards late responses. Cancellation cannot forcibly stop a synchronous
SDK worker already inside provider I/O. Its transport timeout remains active.
The portal preset may need more time than the project allows. No automatic
fallback, second model call or tool execution follows a timeout.

## Step 4B acceptance gate

Pending. The inspected Developer B sandbox snapshot (0ff3ec0) has
WorkspaceManager.prepare_workspace and cleanup_workspace. Sandbox.execute
accepts an image and an execution plan and returns SandboxResult. Developer B
still needs to expose build_test_catalog and run_tests through EnvironmentPort,
own the trusted task-specific group mapping, and produce shared TestResult
objects with correct started, outcome, commit and truncation fields.
Setup failures use EnvironmentOperationError. Test infrastructure failures
must return error/inconclusive. Do not build execution plans from model input.

After joint sandbox review, use tests.real_environment.real_environment_suite
from a controlled local integration entry point. Supply an actual configured
EnvironmentPort and IssueClient and a RealFixture with two distinct full SHAs
in one approved public repository. The passing group must pass at both pins.
The first pin also needs registered groups for assertion failure, timeout,
runner error and successful output over 4000 characters.

```python
import unittest
from tests.real_environment import real_environment_suite

def verify(environment, issues, fixture):
    suite = real_environment_suite(environment, issues, fixture)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise RuntimeError("Real Environment checks failed")
```

These five checks are explicitly opt-in. They compare reported pins and
results, exercise quota and rejection, and request cleanup including a retry.
The integration owner must independently verify actual checkout contents,
default HEAD resolution, discovery, pagination fixtures and adapter registration,
resource removal and isolation across tasks. Capture sandbox evidence for
non-root execution, network denial, mounts, CPU, memory, PID limits, process-tree
termination and output truncation. No external investigation is enabled here.
