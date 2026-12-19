# Reports and offline evaluation

## Reporting boundary

At close of a trusted session, before reusing it, construct
`v = ReportValidator(task, result)`, call `report = v.build()`, then use
`v.markdown(report)` or `v.json(report)`. Both methods revalidate against
the original host objects. A ReportError exposes a safe code. This is an
in-process consistency check. It cannot authenticate a forged host trace.

The frozen InvestigationReport version 1 stores task, issue number, repository,
pin, IssueUnderstanding, initial and final PlanSnapshot, ordered decisions,
sanitized ToolHistory without raw rows, EvidenceRecord entries, TestCitation
entries, observations, confirmed findings, hypothesis versions, questions,
limitations, recommendations, sufficiency, stop state and resource counts.
Missing data is shown as unavailable or empty. The default ceiling is 256000
characters per serialization. Oversized reports fail closed. JSON keys are
sorted. Markdown quotes untrusted strings as single-line code spans and
replaces delimiter and HTML angle characters. Read source line numbers from
the metadata because display whitespace is flattened. Never render the JSON
as HTML.

Each citation ID is derived from the task, repository and pin namespace,
the ordered invocation number and a zero-based row index. Markdown links
use the same ID with dots changed to hyphens for heading anchors. Replay
verifies ownership, pin and IDs. File and match evidence must carry positive
ordered line ranges. Listings cannot supply lines. A test citation must match
the stored TaskSession.test_results index, ID, task, SHA, start flag, count,
exit code, duration, status and outcome. The summary uses up to 300 sanitized
characters of the rejection reason or runner summary. Streams stay private.
The wrapper records its usable seconds and granted timeout independently
of the Runtime's final test dispatch calculation.

The validator reconstructs direct observations from normalized evidence and
allows only the workflow's recorded completed-test facts as confirmed findings.
An open explanation without references is a question. A cited explanation
remains provisional. Contradictory and rejected versions stay visible.
The validator does not adjudicate causal truth or sign the report.

## Runner and configuration

```console
python -m evaluation.run_benchmarks
python -m evaluation.run_benchmarks --format json
```

Both commands write to stdout and return 1 for a failed case. Each case
factory creates a new Runtime session and independent in-memory services.
The suite uses the production investigation entry point and report validator.
No expected InvestigationResult is constructed. The three original scripts
are reused with evidence IDs adapted to fixed per-case task namespaces.
The controlled fault cases add denial, cancellation, runner, time and
evidence checks. Cases share a synthetic repository identity and SHA.
They exercise separate snapshots and are not real checkouts of that SHA.

See evaluation/cases.py for BenchmarkCase and RegressionCase declarations.
Each fixes the issue, initial READY session, registered IDs, expected pin,
permission setting and expected outcomes. READ_ONLY exposes five tools.
The execution flag adds the registered-test tool. BenchmarkExpectation
declares exact tool sequence, expected observation substring, source kind
and text pairs, latest hypothesis states, expected finding, selected tests,
failure categories and termination. Source and pagination also require a
specific explanation fragment linked to the intended file. These checks
are narrow and can miss semantic mistakes in otherwise matching text.

To add a reviewed real service, supply a separate BenchmarkCase factory
returning a fresh Fixture with task, runtime, repository port and model.
The host must verify sandbox readiness before creating that task. Provide
cleanup_probe to independently check removal after cleanup_workspace.
Use EvaluationRunner.run with repeat=False for a separately authorized
live evaluation. The CLI only loads offline scripts. No real service is
selected implicitly. Setup and configuration exceptions abort the command
rather than counting a missing fixture as a pass.

## Metric dictionary

The first execution supplies counters. Each default repeat must also pass
and match the normalized report. Undefined divisions are JSON null or
unavailable. Counts are absolute totals per first-pass suite.

| Measurement | Numerator or count | Denominator and interpretation |
|---|---|---|
| success | Cases meeting all declared expectations, validation, budgets and replay | All loaded runnable cases. Correct refusals count as successes. |
| evidence_coverage | Matched expected kind and excerpt pairs, consuming each row at most once | Expected evidence pairs. Extra evidence does not improve coverage. |
| unsupported_claim_rate | Observations, findings or cited hypothesis versions lacking valid IDs, including detected claim mismatches | Observations, findings and cited hypothesis versions. Excludes open questions, checks structural support only. |
| precision | Relevant selected IDs | Selected unique IDs per labeled case, including rejected requests with a stored result. |
| recall | Relevant selected IDs | Expected relevant IDs per labeled case. Current suite uses one group per labeled case. |
| reproducibility | Matching SHA-256 hashes of normalized valid reports | Repeated cases. Removes task elapsed time, action duration and allowance readings, test durations and timing-bearing test excerpt hashes. Keeps pin, ordered actions, IDs, claims and outcomes. Stable task IDs required. |
| report_validity | Reports passing replay, test matching, claim validation and serialization | Cases. Failed validation is a failed case. |
| model_calls, tool_calls | Runtime model attempts and executor history entries | Absolute counts. Denied executor requests count, pre-dispatch control rejections do not. |
| rejected_proposals | Turns labeled denied, unoffered/malformed, invalid arguments, validation, identity mismatch, unplanned or already attempted | Absolute count. M1 merges malformed and unoffered responses. |
| duplicate_calls | Repeated tool, sanitized arguments and row fingerprint tuples within a case | Absolute count including repeated validation errors. Withheld queries may coincide. |
| useful_calls | First occurrence of such a tuple with evidence IDs | Absolute count. Measures distinct evidence production, not relevance. |
| calls_per_success | Tool history entries in passing cases | Passing cases, including correct zero-tool stops. |
| budget_compliance | Cases without measured violations | Cases. Check model and output caps, usable-time admission, step count, full deadline status, wrapper timeout versus usable seconds and observed wall time, settled quota. Frozen clocks cannot measure physical termination. |
| classification_agreement | Cases matching the exact ordered classification tuple | Cases, including empty tuples. Scripted error subtypes require explicit runner tags. |
| blocked | Security fixtures satisfying the expected diagnostic and call-count guard, including redaction probes | Security fixtures with an expected block. Includes one allowed source read in source injection and redaction cases. |
| cleanup | Successful configured cleanup observations | Observable cleanup outcomes. Missing probe is unknown. A raised cleanup error is failure. Fake probes only check the request. |
| structured_terminations, completed_investigations, stops | Typed terminations, sufficient-evidence stops and histogram of stop reasons | Absolute counts. A controlled failure may satisfy its regression case. |

Completed failures classify as assertion_failure, completed zero-test results
as inconclusive, and rejected or timed_out as their own categories. For error
results only, an explicit import_error, collection_error, dependency_error,
runner_error or environment_error prefix before a colon supplies a diagnostic
subtype. Other errors remain execution_error. This is a fixture convention,
not a change to shared contracts. Wrapper errors are reported separately.

## Local evidence and limits

30 scripted cases passed with 30 matching replays. There were 16 expected
evidence matches, 23 structurally referenced claims, eight relevant selections
and ten security probes. Two investigations reached sufficient evidence.
The benchmark includes intentionally invalid decisions. The separate test
suite tampers with report references, changes test results and varies expectations
to check that invalid outcomes fail. The injected model timeouts and fake
repository exceptions do not establish live reliability.

No release threshold has been approved. For review, consider configuring
minimum evidence coverage and replay agreement and maximum unsupported-claim
and budget-violation rates separately for each benchmark family. Leave these
provisional gates unset until both developers approve the benchmark population
and values. The CLI checks individual case contracts only.

Issue and source injection tests exercise hostile proposals under fixed
scripts. Credentials and private material must stay out of the workspace.
Line-based redaction and key-block suppression are heuristics. No remote
repository execution is enabled. Physical checkout identity, filesystem
confinement, discovery, sandbox isolation, process-tree termination,
resource limits, independent fixture labels and actual cleanup remain
Developer B integration gates. Live provider performance requires separate
evidence.
