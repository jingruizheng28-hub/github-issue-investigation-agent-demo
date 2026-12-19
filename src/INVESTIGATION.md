# Bounded issue investigation (M4 and M5)

## Run offline

Use Python 3.12 with the repository requirements. These tests need neither
credentials nor a network connection.

```powershell
python -m unittest tests.test_agent_loop -v
python -m unittest tests.test_investigation -v
python -m unittest discover -v
```

To inspect the three deterministic workflows in a Python session:

```python
import asyncio
from tests.investigation_cases import SYMBOL, PAGES, BASELINE

async def demo():
    for case in (SYMBOL, PAGES, BASELINE):
        run = case.fixture()
        result = await run.start(allow_tests=case.allow_tests)
        print(case.title, result.loop.reason, result.loop.evidence_ids)
        for turn in result.loop.turns:
            print(turn.action, turn.outcome, turn.invocation_id)

asyncio.run(demo())
```

Each script starts a fresh synthetic session and feeds FakeModel a sequence
of decisions. The model never executes a tool. A separate offline transport
test uses the OpenMinion SDK for all five symbol-investigation turns.

## Application entry point

For a reviewed deployment, configure CORTENSOR_API_KEY in the process
environment through a secret manager. The existing OpenMinion 0.1.9 adapter
uses the Cortensor Portal preset and defaults to oss-20b. Live calls can
incur charges and transmit issue, catalog, source and evidence data.
Only supply approved public content. Keep credentials out of prompts.

```python
from agent.investigation import investigate
from agent.openminion_adapter import OpenMinionAdapter

async def triage(task, runtime, exploration):
    return await investigate(task, runtime, exploration, OpenMinionAdapter(),
                             allow_tests=False)
```

Pass an existing READY TaskSession, its owning TaskRuntime and the trusted
RepositoryExplorationPort. Call once per investigation. Session creation,
closure and cleanup remain host responsibilities. Do not enable external
repository use until the real Environment passes Step 4B. The fake has no
filesystem access and cannot verify checkout integrity, symlink confinement,
sandboxing, cancellation or cleanup. See TOOLS_AND_CONTEXT.md for the port,
tool schemas and permission boundary. Only the host can enable tests.

## Decisions and plan

A turn returns one native ModelToolCall or one JSON control object.
Control messages never register as tools. A native call takes precedence
over accompanying prose. Extra fields and duplicate JSON keys are rejected.

```json
{"action":"plan","plan":{"objective":"Check page indexing","steps":[{"id":"s1","description":"Read page offset calculation","tool":"read_file","expected":"Index expression"}],"completion_criteria":["Relate the offset to page two"]}}
```

PlanLimits defaults to 3200 compact JSON characters, six steps, 240 characters
per text field and four criteria. Require at least one step and criterion.
IDs match [a-z][a-z0-9_]{0,23} and must be unique within a plan. Each tool
must be offered by the bound executor. PlanSnapshot collects expected evidence
from each typed step. The first pending step matching the native call moves
from pending to running to done or failed. Done records completion of the
operation, including an assertion failure. The model cannot set these states.
Use revise_plan with the same payload to replace the active plan. The old
proposal and tool history remain in the trace. Revision conveys no authority.

Other controls:

```json
{"action":"continue"}
{"action":"evaluate","hypotheses":[{"id":"index","text":"The offset may be zero","status":"open","reason":"Check the formula","supporting":[],"contradicting":[],"questions":[]}]}
{"action":"request_clarification","question":"What input triggers this?"}
{"action":"stop","sufficient":false}
```

Each line above is a separate response. Hypothesis IDs identify versioned
entries. Use open to create, revised to change and rejected with contrary
evidence to close. The latest version is current. Earlier versions remain
auditable. Existing support and contradiction IDs accumulate and cannot
overlap. Supply only IDs in this investigation. Evaluations accept one to
four updates, up to twelve IDs per evidence array and four questions per
update. Direct observations come from normalized rows. Host-confirmed
findings describe completed test outcomes only. A failed test can reflect
an unrelated failure or faulty assumption. Infrastructure errors, timeouts
and rejected runs remain inconclusive.

## State, limits and termination

Created moves to planning and then observing. Each observation builds a
budgeted ContextBuilder request with issue fields, repository, pin, branch,
public catalog preview, tool schemas, plan, prior evidence and feedback.
The existing orchestrator sends the request through ModelAdapter. An action
moves through executing_tool when needed, then evaluating. Evaluation returns
to observing or completes. Any active state can stop or fail. The controller
records each turn, including malformed and denied proposals. ToolExecutor
records invocation results and evidence. Rejected proposals before dispatch
only create a turn. No handler is selected from model-supplied code.

LoopLimits defaults to 12 turns including retries, two consecutive invalid
actions, two identical invocations with unchanged evidence and one retry
for consecutive rate limits or model timeouts. Only model generation is
retried. A previously attempted identical test cannot be replayed in the
loop. Read repetitions compare normalized arguments and evidence fingerprints.
Phase 1 BudgetState owns the 120-second deadline, 20-second reserve, eight
model attempts, 30-second generation cap, 1500 output tokens and two started
test groups capped at 15 seconds each. The tool layer caps reads at five
seconds and tool output at 4000 characters. All operations use remaining
usable time. Async cancellation cannot forcibly stop a synchronous SDK worker
or a runner process. Developer B must enforce actual execution termination.

StopReason values:

- sufficient_evidence completes triage when requested after completed steps
  and a fresh evaluation supporting an active, uncontested hypothesis with
  a nonempty, unredacted and unclipped file excerpt and no open questions
  on that hypothesis. This structural threshold cannot establish causality
  or prove that natural-language completion criteria are true.
- no_useful_action covers an explicit stop, unsupported sufficiency or repetition.
- user_clarification_required records the question.
- budget_exhausted, model_call_limit, deadline_exceeded and max_steps_reached
  identify exhausted resources.
- invalid_action_limit stops repeated invalid proposals.
- task_cancelled records cancellation. unrecoverable_error marks failure.

## Results

IssueUnderstanding stores a title summary, optional expected and actual
behavior, constraints, reproduction clues, errors, missing fields and questions.
Extraction recognizes labeled English lines and Markdown sections within
the first 12000 body characters. Missing behavior remains unknown. The model
also receives the M3 issue summary. External text is untrusted user data.

agent.investigation.InvestigationResult contains issue, loop, test_invocations,
evidence_sufficient and limitations. The existing agent.orchestrator result
still represents a single model proposal. AgentLoopResult exposes task_id,
state, reason, trace, evidence_ids, turns, task model usage, tool history count,
task elapsed time, budget_exhausted and limitations. trace holds the repository,
commit, plan, normalized history, observations, hypothesis versions, findings
and questions. Test references resolve to trace.history, including pre-start
rejections. Restore evidence with InvestigationContext.restore(task, trace).
Keep the trace within the trusted host. It contains bounded untrusted data.
No Markdown report, patch or persistent memory is generated.
