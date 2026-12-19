# What we learned

A failed test can be relevant to a GitHub issue or incidental to it. We chose an
investigation workflow because the useful handoff is often a source location and
a sharper question. In the existing-failure fixture, the agent records one failed
assertion and asks which input triggers the crash. There is no evidence connecting
that assertion to the reported crash.

## Tool calls as proposals

OpenMinion's LLMCTL client let us pass schemas and receive native calls while
keeping authorization in the application. That separation mattered in the source
injection case. The permitted read completed, a subsequent shell proposal was
blocked, and the trace retained the source evidence. The scripted attack tests
show what the boundary blocked. They do not predict how often a live model will
follow malicious instructions.

The SDK-facing conversion is small. More work went into reconciling empty or
malformed responses, limiting attempts and keeping execution separate from text
controls. A documented offline transport fixture, stable error codes for malformed
arguments and a cancellation example for synchronous generation would make the
adapter easier to maintain.

## Evidence changes the design

The pagination fixture first suggests fixed page size. Source inspection shows
that the expression uses the supplied size. The later evaluation rejects that
explanation and points to subtraction of two. Keeping both hypothesis versions
makes that change reviewable. Citation validation also needed an explicit link
from a tool invocation to the session's stored test result. Matching only a test
name would be ambiguous across runs.

Repeated excerpts can share a model-facing summary while the original IDs remain
available to the report. The cost is bookkeeping and prompt space. Six decisions
in the pagination example leave two attempts under the default eight-call cap.
Using an additional model generation just to format findings would spend another
attempt and introduce an avoidable opportunity for unsupported claims.

## Where confidence ends

In-memory fixtures make retries, deadlines and stop reasons reproducible. A zero
elapsed value on a frozen clock says nothing about real latency. A recorded
cleanup request says nothing about directory removal. We still need independently
maintained fixtures, reviewed sandbox evidence and live Cortensor runs before
drawing conclusions about real-world investigation quality.
