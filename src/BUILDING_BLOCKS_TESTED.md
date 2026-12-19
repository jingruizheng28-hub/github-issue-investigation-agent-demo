# Building blocks tested

Local verification used Python 3.12.14 and OpenMinion 0.1.9. Configuration for SDK
tests is the investigation client, oss-20b, strict redaction, SDK retries disabled and a
synthetic credential. The OpenAI-compatible transport function _http_json_post is patched.
Run these commands from the source root in the environment described in README.

```console
python -m unittest tests.test_openminion_adapter tests.test_context -v
python -m unittest tests.test_investigation tests.test_delivery -v
python -m unittest tests.test_agent_loop tests.test_evaluation -v
```

## Verified with mocked SDK transport

Test names below refer to [SDKTests](tests/test_openminion_adapter.py) unless linked otherwise.
Each row records the supplied input, assertion and observed behavior. All use the configuration above.

| Capability and procedure | Expected | Observed | Result | Limit and suggested improvement |
|---|---|---|---|---|
| Initialize controller and generate with test_sdk_wire_and_usage, one ready task | One request to Portal with configured model | One SDK transport call, oss-20b, 1500 output cap | PASS | Does not verify authentication. Provide an official offline transport fixture. |
| Text generation with the same test, synthetic check-parsing response | Extract returned content | Normalized text matched the fixture | PASS | Cannot assess quality. Publish a small provider conformance suite. |
| Usage with the same test, 11 input and 2 output | Preserve 13 total | All three counts matched | PASS | Missing provider counts are possible. Document derived versus observed totals. |
| Tool definitions with test_native_proposal_without_execution and [context SDK test](tests/test_context.py) | Supply public schemas and preserve arguments | Native test proposal parsed without dispatch, five read tools offered in context mode | PASS | Provider schema adherence unknown. Include schema-error examples. |
| Structured call with [test_offline_sdk_to_context](tests/test_context.py), README read proposal | Preserve requested path and lines | Host explicitly executed the proposal and retained IDs | PASS | Fake file service only. Keep proposal-only examples alongside automatic tool examples. |
| Multiple turns with [test_openminion_offline_loop](tests/test_investigation.py) and [test_openminion_mocked_transport](tests/test_delivery.py) | Five symbol and six pagination calls through production loop | Both counts matched, report carried sufficient-evidence stop | PASS | Scripted responses determine actions. Add provider-independent replay utilities. |
| test_sdk_errors_no_retry_or_secret with timeout, 429-style rate code, authentication and provider errors | One attempt, safe typed error | Correct project error types, no raw detail, one transport call per attempt | PASS | Simulated errors only. Expose stable machine-readable error categories. |
| test_malformed_wire with empty payload and broken tool arguments | Reject invalid response | MalformedResponse surfaced | PASS | Some shapes need adapter-side checks. Include stable field paths in SDK errors. |
| test_empty_catalog_and_short_budget with 3.5 seconds usable | No tools and timeout at most 3 seconds | Both assertions passed | PASS | No stalled network involved. Document in-flight cancellation guarantees. |

## Verified offline without a live provider

- **PASS** — test_missing_key removes the environment variable. The adapter rejected
  dispatch and made zero transport calls. An official configuration preflight would help.
- **PASS** — [orchestrator tests](tests/test_orchestrator.py) exercised a stalled async model
  and a late response. Both raised ModelTimeout. This does not establish worker termination.
- **PASS** — [delivery tests](tests/test_delivery.py) exercised the two live command guards.
  Missing opt-in and missing configuration each stopped before the runner.
- **PASS** — [evaluation tests](tests/test_evaluation.py) and the 30 scripted cases cover
  bounded decisions, errors, citations and cleanup requests. FakeModel is a project fixture
  implementing ModelAdapter. These runs do not measure SDK throughput or model accuracy.

## Real model and real Environment

**NOT RUN** — Live generation, provider-side tool compliance, actual usage or billing,
latency and network failure recovery. No paid calls were authorized for this batch.
Use the opt-in command in README. Capture the model, date, sanitized stop reason,
request count and any provider-side evidence independently. A mocked response is
insufficient for this check.

**PENDING** — Real repository and sandbox evaluation requires Developer B's implementation.
No new SDK defect was established by these tests. Suggestions above are integration feedback.
