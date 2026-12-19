"""Bounded, single-task controller. Model turns and tool invocations stay separate."""

import asyncio
import json
from dataclasses import asdict, dataclass, replace
from enum import StrEnum

from shared import TaskStatus

from .budget import ModelBudgetExceeded
from .context import (
    ConfirmedFinding, ContextBuilder, HypothesisStatus, InvestigationContext, Observation,
    PlanSnapshot, StepStatus, Trace, digest,
)
from .decisions import Action, INSTRUCTIONS, PlanLimits, parse_decision
from .model import MalformedResponse, ModelProviderError, ModelRateLimited, ModelTimeout
from .orchestrator import InvestigationOrchestrator
from .session import TaskSession
from .tools import ToolExecutor


class State(StrEnum):
    CREATED = "created"
    PLANNING = "planning"
    OBSERVING = "observing"
    EXECUTING = "executing_tool"
    EVALUATING = "evaluating"
    COMPLETED = "completed"
    STOPPED = "stopped"
    FAILED = "failed"


class StopReason(StrEnum):
    SUFFICIENT_EVIDENCE = "sufficient_evidence"
    NO_USEFUL_ACTION = "no_useful_action"
    BUDGET_EXHAUSTED = "budget_exhausted"
    MODEL_CALL_LIMIT = "model_call_limit"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    MAX_STEPS_REACHED = "max_steps_reached"
    UNRECOVERABLE_ERROR = "unrecoverable_error"
    INVALID_ACTION_LIMIT = "invalid_action_limit"
    USER_CLARIFICATION_REQUIRED = "user_clarification_required"
    TASK_CANCELLED = "task_cancelled"


@dataclass(frozen=True)
class LoopLimits:
    max_steps: int = 12
    invalid: int = 2
    repeats: int = 2
    retries: int = 1
    plan: PlanLimits = PlanLimits()

    def __post_init__(self):
        for n in (self.max_steps, self.invalid, self.repeats, *asdict(self.plan).values()):
            if type(n) is not int or n < 1:
                raise ValueError("Expected a positive limit")
        if type(self.retries) is not int or self.retries < 0:
            raise ValueError("Invalid retry count")


@dataclass(frozen=True)
class Turn:
    action: str
    outcome: str
    invocation_id: str | None = None
    plan: PlanSnapshot | None = None


@dataclass(frozen=True)
class AgentLoopResult:
    task_id: str
    state: State
    reason: StopReason
    trace: Trace
    evidence_ids: tuple[str, ...]
    turns: tuple[Turn, ...]
    model_calls: int
    tool_calls: int
    elapsed_ms: int
    budget_exhausted: bool
    limitations: tuple[str, ...]


def transition(current: State, target: State):
    allowed = {
        State.CREATED: (State.PLANNING,),
        State.PLANNING: (State.OBSERVING,),
        State.OBSERVING: (State.EVALUATING, State.EXECUTING),
        State.EXECUTING: (State.EVALUATING,),
        State.EVALUATING: (State.OBSERVING, State.COMPLETED),
    }
    if current not in allowed or target not in (*allowed[current], State.STOPPED, State.FAILED):
        raise ValueError("Invalid loop transition")
    return target


def observed_fact(record, row):
    """Single projection used for observation and report consistency checks."""
    if record.source_type == "test":
        if row["tests_run"] is None:
            return f"{record.test_id}: {record.summary}, tests run 未知"
        return f"{record.test_id}: {record.summary}, {row['tests_run']} tests run"
    if record.path:
        if record.start_line:
            return f"{record.path} lines {record.start_line}-{record.end_line}: {record.excerpt[:160]}"
        return record.path
    return record.excerpt[:180]


class AgentLoop:
    """Use once per investigation. Runtime owns model accounting, deadline and test slots."""

    def __init__(self, task: TaskSession, context: InvestigationContext,
                 orchestrator: InvestigationOrchestrator, executor: ToolExecutor,
                 *, briefing: dict, limits: LoopLimits = LoopLimits()):
        if not executor.bound_to(task) or executor.context is not context:
            raise ValueError("Mismatched host binding")
        self.task, self.context = task, context
        self.orchestrator, self.executor = orchestrator, executor
        self.limits, self.briefing = limits, briefing
        self.state = State.CREATED
        self.turns = []
        self.limitations = []
        self.invalid = self.retries = 0
        self.signatures = {}
        self.evaluated = set()
        self._evaluated_support = {}
        self.attempted_tests = set()
        self.tools = {d.name for d in executor.definitions()}
        if "run_registered_test" not in self.tools:
            self.limitations.append("Test execution disabled by host")

    def _move(self, state):
        self.state = transition(self.state, state)

    def _boundary(self):
        if self.task.budget.is_expired():
            if self.task.status == TaskStatus.READY:
                self.task.status = TaskStatus.TIMED_OUT
            return StopReason.DEADLINE_EXCEEDED
        if self.task.status != TaskStatus.READY or not self.executor.bound_to(self.task):
            return StopReason.UNRECOVERABLE_ERROR
        if self.task.budget.usable_seconds() <= 0:
            return StopReason.BUDGET_EXHAUSTED
        return None

    def _finish(self, reason):
        budget = self.task.budget
        final = State.STOPPED
        if reason == StopReason.UNRECOVERABLE_ERROR:
            final = State.FAILED
        elif reason == StopReason.SUFFICIENT_EVIDENCE:
            final = State.COMPLETED
        self._move(final)
        exhausted = reason in (StopReason.MODEL_CALL_LIMIT, StopReason.BUDGET_EXHAUSTED,
                               StopReason.DEADLINE_EXCEEDED, StopReason.MAX_STEPS_REACHED)
        elapsed = budget.config.task_timeout_seconds - budget.remaining_seconds()
        return AgentLoopResult(
            self.task.task_id, final, reason, self.context.snapshot(), tuple(self.context.evidence),
            tuple(self.turns), budget.model_calls, len(self.context.history),
            int(elapsed * 1000), exhausted, tuple(dict.fromkeys(self.limitations)),
        )

    def _reject(self, action, reason, invocation=None):
        self.turns.append(Turn(action, reason, invocation))
        self.invalid += 1
        if self.invalid >= self.limits.invalid:
            return StopReason.INVALID_ACTION_LIMIT

    def _advance(self, step, status):
        plan = self.context.plan
        self.context.add(replace(plan, steps=tuple(
            s.advance(status) if s.id == step.id else s for s in plan.steps
        )))

    def _observe(self, result):
        """Derive direct facts only from actual normalized rows."""
        for ref, row in zip(result.evidence_ids, result.data, strict=True):
            record = self.context.evidence[ref]
            fact = observed_fact(record, row)
            if record.source_type == "test":
                if row["test_outcome"] != "passed":
                    self.limitations.append(f"{record.summary} does not establish a product defect")
                if row["execution_status"] == "completed":
                    self.context.add(ConfirmedFinding(fact, (ref,)))
            self.context.add(Observation(fact, (ref,)))
        if result.truncated:
            self.limitations.append("Tool response truncated")

    def _reset_evaluations(self):
        self.evaluated.clear()
        self._evaluated_support.clear()

    def _accept_hypothesis(self, hypothesis):
        seen = getattr(self.context, "_model_seen", ())
        support = frozenset(hypothesis.supporting).intersection(seen)
        self.context.add(hypothesis)
        self._evaluated_support[hypothesis.id] = support
        self.evaluated.add(hypothesis.id)

    def _sufficient(self):
        # A supported explanation can be enough for triage, never a proven root cause.
        plan = self.context.plan
        if not plan or any(s.status != StepStatus.DONE for s in plan.steps):
            return False
        latest = {h.id: h for h in self.context.hypotheses if h.id in self.evaluated}
        clipped = {event.invocation_id for event in self.context.history if event.truncated}
        for h in latest.values():
            if h.status == HypothesisStatus.REJECTED or h.contradicting or h.questions:
                continue
            # Standalone context projections have no evaluation timeline.
            seen = (self._evaluated_support.get(h.id, ()) if isinstance(self, AgentLoop)
                    else getattr(self.context, "_model_seen", ()))
            for key in h.supporting:
                if key not in seen:
                    continue
                record = self.context.evidence[key]
                if (record.source_type == "file" and record.excerpt.strip()
                        and record.invocation_id not in clipped
                        and "[redacted]" not in record.excerpt
                        and not record.excerpt.endswith("[truncated]")):
                    return True
        return False

    async def _execute(self, turn, call):
        plan = self.context.plan
        step = next((s for s in plan.steps if s.tool == call.name and
                     s.status == StepStatus.PENDING), None) if plan else None
        if step is None or call.name not in self.tools:
            return self._reject("tool_call", "not_planned_or_permitted")
        try:
            signature = digest([call.name, json.dumps(call.arguments, sort_keys=True, allow_nan=False)])
        except (TypeError, ValueError, RecursionError):
            return self._reject("tool_call", "invalid_arguments")
        if signature in self.attempted_tests:
            return self._reject("tool_call", "test_already_attempted")
        if reason := self._boundary():
            self.turns.append(Turn(call.name, reason.value))
            return reason
        self._move(State.EXECUTING)
        self._reset_evaluations()
        self._advance(step, StepStatus.RUNNING)
        try:
            result = await self.executor.execute(turn)
        except (Exception, asyncio.CancelledError):
            self._advance(step, StepStatus.FAILED)
            raise
        self._move(State.EVALUATING)
        rejected = result.error in ("authorization", "validation", "unknown_tool", "lifecycle")
        test = call.name == "run_registered_test"
        if test and not rejected:
            self.attempted_tests.add(signature)
        completed = result.success and (not test or result.data[0]["execution_status"] == "completed")
        self._advance(step, StepStatus.DONE if completed else StepStatus.FAILED)
        if rejected:
            return self._reject(call.name, result.error, result.invocation_id)
        self.invalid = 0
        self.turns.append(Turn(call.name, result.error or result.summary, result.invocation_id))
        self._observe(result)
        if result.error:
            self.limitations.append(f"{call.name} returned {result.error}")
        if reason := self._boundary():
            return reason
        fingerprints = tuple(self.context.evidence[k].fingerprint for k in result.evidence_ids)
        before, count = self.signatures.get(signature, (None, 0))
        count = count + 1 if before == fingerprints else 1
        self.signatures[signature] = fingerprints, count
        if count >= self.limits.repeats and (before is not None or not fingerprints):
            return StopReason.NO_USEFUL_ACTION

    async def _turn(self):
        self._move(State.OBSERVING)
        briefing = dict(self.briefing, plan_limits=asdict(self.limits.plan),
                        last_action=self.turns[-1].outcome if self.turns else "plan required",
                        test_slots=self.task.budget.available_test_slots)
        builder = ContextBuilder(instructions=INSTRUCTIONS, briefing=briefing)
        try:
            turn = await self.orchestrator.investigate(
                self.task, executor=self.executor, builder=builder)
        except (ModelRateLimited, ModelTimeout) as exc:
            self._move(State.EVALUATING)
            self.turns.append(Turn("model", type(exc).__name__))
            self.retries += 1
            if self.retries > self.limits.retries:
                return self._boundary() or StopReason.UNRECOVERABLE_ERROR
            return None
        except MalformedResponse:
            self.retries = 0
            self._move(State.EVALUATING)
            return self._reject("model", "malformed_or_unoffered")
        except ModelProviderError:
            self.turns.append(Turn("model", "provider_failure"))
            return self._boundary() or StopReason.UNRECOVERABLE_ERROR
        self.retries = 0
        if (turn.task_id, turn.commit_id) != (self.context.task_id, self.context.commit_id):
            self._move(State.EVALUATING)
            return self._reject("model", "identity_mismatch")
        try:
            decision = parse_decision(turn.response, self.context, self.tools, self.limits.plan)
        except (TypeError, ValueError, RecursionError):
            self._move(State.EVALUATING)
            return self._reject("model", "invalid_decision")
        if decision.call:
            reason = await self._execute(turn, decision.call)
            if self.state == State.OBSERVING:
                self._move(State.EVALUATING)
            return reason
        self._move(State.EVALUATING)
        self.invalid = 0
        self.turns.append(Turn(decision.action.value, "accepted", plan=decision.plan))
        if decision.plan:
            self._reset_evaluations()
            self.context.add(decision.plan)
        elif decision.action == Action.EVALUATE:
            for hypothesis in decision.hypotheses:
                self._accept_hypothesis(hypothesis)
        elif decision.action == Action.CLARIFY:
            self.context.add(decision.question)
            return StopReason.USER_CLARIFICATION_REQUIRED
        elif decision.action == Action.STOP:
            if decision.sufficient and self._sufficient():
                return StopReason.SUFFICIENT_EVIDENCE
            if decision.sufficient:
                self.limitations.append("Insufficient source support for the proposed stop")
            return StopReason.NO_USEFUL_ACTION

    async def run(self) -> AgentLoopResult:
        self._move(State.PLANNING)
        try:
            for _ in range(self.limits.max_steps):
                if reason := self._boundary():
                    return self._finish(reason)
                if reason := await self._turn():
                    return self._finish(reason)
            return self._finish(self._boundary() or StopReason.MAX_STEPS_REACHED)
        except ModelBudgetExceeded:
            budget = self.task.budget
            limit = budget.model_calls >= min(8, budget.config.max_model_calls)
            return self._finish(self._boundary() or (StopReason.MODEL_CALL_LIMIT if limit
                                                     else StopReason.BUDGET_EXHAUSTED))
        except asyncio.CancelledError:
            self.turns.append(Turn(self.state.value, "cancelled"))
            return self._finish(StopReason.TASK_CANCELLED)
        except Exception:
            self.turns.append(Turn(self.state.value, "unexpected_failure"))
            return self._finish(StopReason.UNRECOVERABLE_ERROR)
