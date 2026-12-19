"""Read-only observations on A's actual ModelAdapter and the pinned SDK entry point."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import asdict
import re
import sys

from agent.context import digest, encode
from agent.model import (MalformedResponse, ModelProviderError, ModelRateLimited,
                         ModelResponse, ModelTimeout)

from .safety import decode, natural, public, require, signals


READ = {"get_repository_metadata", "get_test_catalog", "list_repository_files", "search_code", "read_file"}
TEST = "run_registered_test"
_ACTIONS = {"plan", "revise_plan", "evaluate", "request_clarification", "continue", "stop"}
_attempt = ContextVar("pr7_model_attempt", default=None)


def usage(value):
    result = {}
    for name in ("input_tokens", "output_tokens", "total_tokens"):
        count = getattr(value, name, None)
        result[name] = count if natural(count) else None
    if (getattr(value, "total_source", None) == "derived"
            and result["input_tokens"] is result["output_tokens"] is None):
        result["total_tokens"] = None
    return result


class SDKBoundary:
    """CPython 3.12 local code events, scoped to this observer's ContextVar.

    asyncio.to_thread propagates context. No frames, locals, argument reads,
    patching, wrapping of SDK functions or additional SDK calls. Entry proves
    only call_sync started. Content observations stay at the adapter.
    """

    def __init__(self, method):
        self.code = method.__code__
        self.ident = None

    def __enter__(self):
        monitor = getattr(sys, "monitoring", None)
        if monitor is None:
            return self
        for number in (3, 4):
            try:
                monitor.use_tool_id(number, "PR7 call boundary")
            except ValueError:
                continue
            self.ident = number
            try:
                events = monitor.events
                monitor.register_callback(number, events.PY_START, self._enter)
                monitor.register_callback(number, events.PY_RETURN, self._returned)
                monitor.register_callback(number, events.PY_UNWIND, self._unwind)
                monitor.set_local_events(number, self.code, events.PY_START | events.PY_RETURN)
                # PY_UNWIND is non-local in CPython 3.12. Ignore every other code object.
                monitor.set_events(number, events.PY_UNWIND)
            except (ValueError, RuntimeError):
                self.__exit__(None, None, None)
            break
        return self

    def observe_input(self, payload, provider):
        boundary, row = _attempt.get()
        require(boundary is self, "sdk_binding")
        row.update(sdk_provider=provider, sdk_transport=payload.provider, sdk_model=payload.model,
                   sdk_input_sha256=input_digest(payload))
        row["sdk_input_matches"] = row["sdk_input_sha256"] == row["adapter_input_sha256"]
        require(row["sdk_input_matches"], "sdk_input_changed")

    def _row(self, code):
        if code is self.code:
            current = _attempt.get()
            if current and current[0] is self:
                return current[1]

    def _enter(self, code, _offset):
        if (row := self._row(code)) is not None:
            row["sdk_entered"] = True
            row["sdk_calls"] += 1
            row["sdk_pending"] = True

    def _returned(self, code, _offset, value):
        if (row := self._row(code)) is not None:
            row.update(sdk_pending=False, sdk_returned=True)
            try:
                row["sdk_usage"] = usage(value.usage)
                row["total_source"] = getattr(value.usage, "total_source", None)
                row["sdk_ok"] = value.ok is True and value.error is None
            except Exception:
                row["sdk_ok"] = None

    def _unwind(self, code, _offset, _exception):
        if (row := self._row(code)) is not None:
            row.update(sdk_pending=False, sdk_returned=False, sdk_ok=False)

    def __exit__(self, *_):
        if self.ident is not None:
            monitor = sys.monitoring
            number, self.ident = self.ident, None
            try:
                monitor.set_events(number, 0)
                monitor.set_local_events(number, self.code, 0)
                for event in (monitor.events.PY_START, monitor.events.PY_RETURN, monitor.events.PY_UNWIND):
                    monitor.register_callback(number, event, None)
            finally:
                monitor.free_tool_id(number)


def input_digest(request):
    return digest([[(m.role, m.content) for m in request.messages],
                   [(t.name, t.description, t.input_schema) for t in request.tools or ()],
                   request.max_output_tokens])


def request_view(request, task, allow_tests):
    """Only top-level A evidence rows count. Never scan the whole prompt for a match."""
    tools = [tool.name for tool in request.tools]
    require(set(tools) == READ | ({TEST} if allow_tests else set()) and len(tools) == len(set(tools)),
            "offered_tools_mismatch")
    require(tuple(m.role for m in request.messages) == ("system", "user"), "unexpected_messages")
    body = decode(request.messages[1].content)
    require(body["repository"] == task.issue.repository_full_name
            and body["commit"] == task.workspace.commit_id, "model_identity_mismatch")
    public(body)
    size = len(encode([[asdict(m) for m in request.messages], [asdict(t) for t in request.tools]]).encode())
    require(size <= task.budget.config.input_token_target
            and 1 <= request.timeout_seconds <= 30 and 1 <= request.max_output_tokens <= 1500,
            "model_limit")
    prefix = digest([task.task_id, task.issue.repository_full_name, task.workspace.commit_id])[:16]
    rows = {}
    for item in body.get("evidence", []):
        ids = item["ids"]
        require(isinstance(ids, list) and ids, "missing_ids")
        for key in ids:
            require(re.fullmatch(prefix + r"-[1-9]\d*\.\d+", key) and key not in rows,
                    "foreign_evidence")
            rows[key] = item
    briefing = body.get("briefing", {})
    history = [key for h in body.get("history", ()) for key in h["ids"]]
    require(set(history) <= rows.keys(), "history_without_source")
    return dict(tools=tools, estimated_input=size, context_truncated=body["truncated"],
                timeout_seconds=request.timeout_seconds, max_output_tokens=request.max_output_tokens,
                catalog_ids=[e["test_id"] for e in briefing.get("catalog", [])],
                catalog_partial=briefing.get("catalog_partial"), issue_http_status=signals(body.get("issue", "")),
                briefing_http_status=signals(encode(briefing.get("issue", {}))),
                history_ids=history, evidence_ids=list(rows), rows=rows)


def decision_view(response):
    """Keep proposed IDs *as written* before A merges references on revisions."""
    if response.tool_calls:
        if len(response.tool_calls) == 1:
            call, = response.tool_calls
            if call.name in READ | {TEST}:
                size = len(encode([call.name, call.arguments, call.call_id]).encode())
                return dict(action=call.name, input_bytes=size, refs=[])
        return dict(action="invalid", refs=[])
    obj = decode(response.text)
    action = obj.get("action")
    require(action in _ACTIONS, "unexpected_action")
    refs, updates = [], []
    if action == "evaluate":
        for h in obj["hypotheses"]:
            require(re.fullmatch("[a-z][a-z0-9_]{0,23}", h["id"])
                    and h["status"] in {"open", "revised", "rejected"}, "invalid_hypothesis")
            updates.append(dict(id=h["id"], status=h["status"]))
            for kind in ("supporting", "contradicting"):
                for key in h[kind]:
                    require(re.fullmatch(r"[0-9a-f]{16}-[1-9]\d*\.\d+", key), "invalid_ref")
                    refs.append(dict(evidence_id=key, kind=kind, hypothesis_id=h["id"], status=h["status"]))
    return dict(action=action, refs=refs, updates=updates, sufficient=obj.get("sufficient")
                if action == "stop" and type(obj.get("sufficient")) is bool else None)


class ObservedModel:
    """A receives exactly the adapter's response or failure. No fallback generation."""

    def __init__(self, adapter, boundary, port):
        self.adapter, self.boundary, self.port = adapter, boundary, port
        self.calls = []
        self._dispatch_stopped = False

    async def generate(self, request):
        task = self.port.task
        observed = self.boundary.ident is not None
        row = dict(request_index=len(self.calls) + 1, response="not_dispatched",
                   adapter_entered=False, sdk_entered=False if observed else None,
                   sdk_calls=0 if observed else None, sdk_returned=None, sdk_pending=False,
                   sdk_ok=None, sdk_usage=usage(None), usage=usage(None), decision=None, rows=None)
        self.calls.append(row)
        row["allocation_ms"] = getattr(self.port.link, "previous_sample_ms", None)
        start = self.port.link.clock()
        row["entered_ms"] = self.port.link.elapsed_ms()
        try:
            require(not self._dispatch_stopped and not any(c["sdk_pending"] for c in self.calls[:-1]),
                    "prior_sdk_pending")
            self.port.check(task.task_id)
            require(row["request_index"] == task.budget.model_calls <= 8, "model_accounting")
            row["adapter_input_sha256"] = input_digest(request)
            row.update(request_view(request, task, self.port.target.allow_tests))
            require(self.port.link.usable_seconds(task.task_id) > 0, "model_time_exhausted")
        except Exception:
            row["duration_ms"] = int((self.port.link.clock() - start) * 1000)
            raise ModelProviderError("Unverified model request") from None
        module = sys.modules.get("agent.openminion_adapter")
        trusted = type(self.adapter) is getattr(module, "OpenMinionAdapter", None)
        attempt = object()
        binding = module._dispatch_attempt.set(attempt) if trusted else None
        token = _attempt.set((self.boundary, row))
        try:
            row["adapter_entered"] = True
            response = await self.adapter.generate(request)
            row["response"] = "returned"
            if isinstance(response, ModelResponse):
                row["usage"] = usage(response.usage)
                try:
                    row["decision"] = decision_view(response)
                except Exception:
                    row["decision"] = {"action": "unparsed", "refs": []}
            return response
        except (ModelProviderError, ModelRateLimited, MalformedResponse, ModelTimeout) as exc:
            row["response"] = type(exc).__name__
            if isinstance(exc, ModelTimeout) and row["sdk_returned"] is None:
                # Only the awaited worker can propagate this attempt's refusal.
                refused = (trusted and type(exc) is ModelTimeout
                           and getattr(exc, "_refused_attempt", None) is attempt
                           and type(self.boundary) is SDKBoundary and self.boundary.ident is not None
                           and row["sdk_entered"] is False and row["sdk_calls"] == 0
                           and self.adapter._pending is None)
                row["sdk_pending"] = not refused
                if refused:
                    self._dispatch_stopped = True
            raise
        except asyncio.CancelledError:
            row["response"] = "cancelled"
            if row["sdk_returned"] is None:
                row["sdk_pending"] = True
            raise
        except BaseException:
            row["response"] = "interrupted"
            if row["sdk_returned"] is None:
                row["sdk_pending"] = True
            raise
        finally:
            _attempt.reset(token)
            if trusted:
                module._dispatch_attempt.reset(binding)
            row["duration_ms"] = int((self.port.link.clock() - start) * 1000)


def totals(calls):
    """One unknown attempt prevents a partial sum masquerading as the whole cost."""
    values = {}
    for key in ("input_tokens", "output_tokens", "total_tokens"):
        counts = []
        for row in calls:
            if ("sdk_entered" in row and (row["sdk_entered"] is not True
                    or row["sdk_returned"] is not True or row["sdk_ok"] is not True
                    or row["sdk_pending"])) or (
                    key == "total_tokens" and row.get("total_source") == "derived"
                    and None in (row["sdk_usage"]["input_tokens"], row["sdk_usage"]["output_tokens"])):
                counts.append(None)
                continue
            count = row["usage"][key]
            counts.append(count if count is not None else row["sdk_usage"][key])
        values[key] = sum(counts) if counts and all(map(natural, counts)) else None
    return values


def usage_reason(row):
    if not row["adapter_entered"]:
        return "adapter_not_entered"
    if row["sdk_pending"]:
        return "sdk_pending"
    if row["sdk_entered"] is False:
        return "sdk_not_entered"
    if row["response"] != "returned" and row["sdk_returned"] is not True:
        return "no_observed_response"
    if row.get("sdk_ok") is False and any(v is not None for v in row["sdk_usage"].values()):
        return "sdk_failure_unverified"
    if any(value is None for value in totals([row]).values()):
        return "usage_not_supplied"
    return None
