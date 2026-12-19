# Phase 2 tools and investigation context

Use Python 3.12 and requirements.txt. OpenMinion 0.1.9 already requires
jsonschema. The registry uses its Draft 2020-12 validator and additionally
requires exact Python string and integer types, excluding bool and floats.

## One host-controlled action

```python
from agent.context import ContextBuilder, InvestigationContext
from agent.orchestrator import InvestigationOrchestrator
from agent.tools import ToolExecutor

async def inspect_once(runtime, task, exploration, model):
    context = InvestigationContext(task)
    executor = ToolExecutor(runtime, task, exploration, context)
    turn = await InvestigationOrchestrator(model).investigate(task, executor=executor)
    # Only the host authorizes dispatch. A text answer has no action.
    if turn.response.tool_calls:
        await executor.execute(turn)
    return context.snapshot(), ContextBuilder().build(
        context, tools=executor.definitions(), target=task.budget.config.input_token_target)
```

Use a single executor and context for the lifetime of a task. Keep the
InvestigationResult envelope in trusted host code. Never deserialize task
identity or history from model output. The default policy offers only
READ_ONLY tools. A trusted host can enable BUDGETED_EXECUTION with
`allow_tests=True`. The SDK receives only M1 ToolDefinition data.
No automatic dispatch, planning loop or follow-up model call is installed.

## Exact tool schemas

Each value below is the input_schema for the indicated tool. All reads
have a five-second ceiling. Only run_registered_test uses BUDGETED_EXECUTION
and the Runtime's effective timeout of at most 15 seconds.

```json
{
  "list_repository_files": {"type":"object","properties":{"path":{"type":"string","minLength":1,"maxLength":240},"limit":{"type":"integer","minimum":1,"maximum":20}},"required":[],"additionalProperties":false},
  "search_code": {"type":"object","properties":{"query":{"type":"string","minLength":1,"maxLength":160},"limit":{"type":"integer","minimum":1,"maximum":20}},"required":["query"],"additionalProperties":false},
  "read_file": {"type":"object","properties":{"path":{"type":"string","minLength":1,"maxLength":240},"start_line":{"type":"integer","minimum":1,"maximum":1000000},"end_line":{"type":"integer","minimum":1,"maximum":1000000}},"required":["path","start_line","end_line"],"additionalProperties":false},
  "get_repository_metadata": {"type":"object","properties":{},"required":[],"additionalProperties":false},
  "get_test_catalog": {"type":"object","properties":{},"required":[],"additionalProperties":false},
  "run_registered_test": {"type":"object","properties":{"test_id":{"type":"string","minLength":1,"maxLength":128}},"required":["test_id"],"additionalProperties":false}
}
```

List from root by omitting path. List and literal search default to ten
items. Ranges are one-based inclusive, ordered and limited to 100 lines.
Blank strings, NUL, invalid UTF-8, sensitive IDs and nonportable paths are
rejected. Use slash-separated names with word characters, dots, spaces
and hyphens. Absolute, parent, drive, UNC, reserved device and encoded
paths are denied. Catalog output includes up to 50 public IDs and
descriptions. Unusable IDs are omitted with truncation flagged.

The wrapper checks the host envelope, owner, pin, READY status, usable
budget, registration, policy and arguments. Default input cap is 2048
UTF-8 bytes for compact JSON [name, arguments, call_id]. Output is bounded
to 4000 compact JSON characters by default, configurable down to 512.
Text can be shortened and trailing rows omitted before evidence IDs are
assigned. A row without room for provenance yields output_limit. Existing
references are never sliced. Error codes include unknown_tool, validation,
authorization, lifecycle, deadline, timeout, output_limit and environment.
Tool success means a valid response was received. Runtime test rejection,
execution error, timeout and assertion failure remain distinct structured
results. Only TaskRuntime.run_registered_test authorizes test IDs, reserves,
settles and stores the original TestResult. The wrapper excludes raw logs.

## Developer B integration pending

The proposed asynchronous RepositoryExplorationPort in agent/exploration.py
requires task_id and commit_id as positional arguments and these keywords.

| Operation | Keywords | RepositoryPage.items |
| --- | --- | --- |
| list_repository_files | path, limit, timeout_seconds | relative Source paths |
| search_code | query, limit, timeout_seconds | matching Source paths, lines and text |
| read_file | path, start_line, end_line, timeout_seconds | Source excerpts inside the requested range |

Return RepositoryPage(task_id, commit_id, items, truncated) with a tuple of
Source(path, start_line, end_line, text). Supply actual locations and bounded
text. Raise TimeoutError for timeout. Verify checkout and ownership on every
call, enforce confinement including symlink and race protection, apply
resource limits, and terminate work on timeout. The wrapper checks returned
identity and locations. Async deadlines require cooperative service code.
The synchronous Phase 1 runner blocks its caller during dispatch and remains
responsible for terminating processes. No coroutine can guarantee that.
Repository name, pin and default branch come from the initialized session.
No live repository adapter or filesystem fallback is supplied. Fake tests
cannot establish sandbox or Step 4B acceptance.

## Evidence and reconstruction

InvestigationContext binds task, repository, commit and bounded issue text.
ToolHistory keeps host invocation ID, tool, redacted arguments (search terms
withheld), status, duration, summary, truncation, normalized rows, hashes and
evidence IDs. Each row creates an immutable EvidenceRecord with evidence_id,
task_id, repository, commit_id, tool, invocation_id, source_type, optional path,
start_line, end_line, test_id and test_run_id, excerpt, summary and fingerprint.
A started group's invocation ID identifies the run locally. Phase 1 supplies
no independent runner ID. Empty results and wrapper errors have history only.

Use context.add with PlanSnapshot, Observation, Hypothesis, ConfirmedFinding
or an unresolved question string. Observations and findings require recorded
IDs. Hypotheses have separate supporting and contradicting IDs. Hosts review
semantic support. Reference checks alone cannot verify a conclusion.
InvestigationContext.restore(task, context.snapshot()) replays trusted
in-memory results in order and restores annotations without re-execution.
This is neither durable memory nor a signed audit log.

ContextBuilder counts serialized messages and definitions using one unit per
UTF-8 byte by default, with an injectable counter. This conservative estimate
excludes provider-specific framing. The input target defaults to 40000 and
does not change the 1500 output cap. If identity and tools cannot fit, building
fails before generation. Relevant IDs and findings take priority, then recent
evidence. Groups retain every ID or are omitted together. Hashes include pin,
source location and sanitized content before wrapper clipping. Distinct started
test runs stay separate. BuiltContext exposes estimated_tokens, included_ids,
omitted_ids, truncated and complete. All external content is user-role JSON.
Redaction is heuristic. Only use reviewed public fixtures and keep credentials
and host paths out of Environment responses.

Run offline with `python -m unittest tests.test_tools tests.test_context -v`
and `python -m unittest discover -v`.
