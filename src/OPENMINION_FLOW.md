# OpenMinion in the investigation workflow

The live entry point [examples/run_openminion_investigation.py](examples/run_openminion_investigation.py)
requires both `--live` and a nonblank CORTENSOR_API_KEY. It injects
`OpenMinionAdapter()` into the same investigation used by the offline example.
The synthetic Environment stays in memory. Only model communication is live.

```mermaid
sequenceDiagram
    participant Host
    participant Loop as AgentLoop
    participant O as InvestigationOrchestrator
    participant A as OpenMinionAdapter
    participant SDK as OpenMinion 0.1.9 LLMCTL
    participant P as Cortensor Portal
    participant T as ToolExecutor and Runtime
    participant E as Environment
    Host->>Loop: Initialized session and bound executor
    loop While a decision fits the remaining budget
        Loop->>O: Request one decision
        O->>O: Build context and charge BudgetState
        O->>A: ModelRequest with offered definitions
        A->>SDK: LLMRequest via call_sync
        SDK->>P: Provider generation
        P-->>SDK: Text or native tool calls
        SDK-->>A: LLMResponse
        A-->>O: ModelResponse and usage
        O-->>Loop: Task and commit bound proposal
        alt Approved tool proposal
            Loop->>T: Execute through registry policy
            T->>E: Authorized task scoped operation when needed
            E-->>T: Structured result
            T-->>Loop: Bounded rows and evidence IDs
            Loop->>Loop: Update observations and next context
        else JSON control
            Loop->>Loop: Validate plan, evaluation or stop
        end
    end
    Loop-->>Host: Typed trace
    Host->>Host: Validate and render report
```

## Where responsibilities change

1. [agent/investigation.py](agent/investigation.py) constructs the task-local context and
   ToolExecutor. [agent/loop.py](agent/loop.py) supplies instructions and a bounded briefing.
2. [agent/orchestrator.py](agent/orchestrator.py) builds M1 ModelRequest messages from
   ContextBuilder and the executor's public ToolDefinition objects. BudgetState charges the
   model attempt before dispatch. No Python handler or workspace path is sent.
3. [agent/openminion_adapter.py](agent/openminion_adapter.py) maps messages to SDK Message
   objects and schemas to ToolSpec. Each generation initializes LLMCTL.from_config with
   strict redaction, zero SDK retries, the permitted tool names, an API key environment
   variable name and the OpenAI-compatible Cortensor endpoint https://api.cortensor.app/v1.
   The provider name selects the SDK transport. The default model is oss-20b.
4. The adapter calls `ctl.client("investigation").call_sync(payload)` in a worker and
   closes the controller in finally. OpenMinion performs provider request construction,
   transport, policy handling and SDK response parsing. The project uses no direct
   HTTP client for model inference.
5. The adapter's _normalize maps SDK text, usage and requested or parsed native calls
   into provider-independent objects. Unsupported dependencies, recovered empty payloads
   and malformed values are rejected. M1 verifies offered tools and permits at most one
   proposal. [agent/decisions.py](agent/decisions.py) parses separate JSON controls.
6. ToolExecutor rechecks task and pin, permissions, schema, time and lifecycle. Runtime
   reserves and settles quota for registered groups. Metadata and catalog come from the
   session. Source reads use the injected port. The SDK never executes repository tools.
7. Each subsequent generation receives a rebuilt view of trace history, evidence and
   hypotheses. The project manages this state. A stop, clarification, budget, cancellation
   or bounded error ends the loop. ReportValidator renders stored facts deterministically.

## Recovery

SDK failures map to sanitized timeout, rate-limit, provider or malformed-response errors.
The loop permits one consecutive retry for a timeout or rate limit. A retry consumes a
model call. The 30-second cap is shortened to usable time, preserving the 20-second
reserve. The async caller rejects late responses. A synchronous worker already in provider
I/O may still finish later. The current implementation does not claim forced cancellation.

Offline SDK tests replace the transport function only. The fully scripted benchmark
uses FakeModel and never contacts the SDK provider. See [verification](BUILDING_BLOCKS_TESTED.md).
