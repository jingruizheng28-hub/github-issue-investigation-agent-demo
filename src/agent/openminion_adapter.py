"""OpenMinion 0.1.9 Cortensor Portal adapter, without Agent tool execution."""

import asyncio
from contextvars import ContextVar
from threading import Lock
import os
from time import monotonic

from openminion.modules.llm import (
    LLMCTL, LLMCtlError, LLMRequest, LLMResponse, Message, ProviderError,
    ToolSpec, is_provider_recovery_fallback_text,
)

from .model import (
    MalformedResponse, ModelError, ModelProviderError, ModelRateLimited,
    ModelRequest, ModelResponse, ModelTimeout, ModelToolCall, TokenUsage,
)


def _failure(error) -> ModelError:
    code = getattr(error, "code", None)
    details = getattr(error, "details", None) or {}
    if code == "TIMEOUT":
        return ModelTimeout("Provider timed out")
    if code == "RATE_LIMITED" or details.get("status_code") == 429:
        return ModelRateLimited("Provider rate limit reached")
    # 0.1.9 reports some invalid wire shapes as generic provider failures.
    if (code in ("EMPTY_PAYLOAD", "EMPTY_URN_CONTENT", "MALFORMED_PAYLOAD", "POLICY_DENIED")
            or "tool_call_index" in details
            or str(getattr(error, "message", "")).startswith("openai response ")):
        return MalformedResponse("Invalid provider payload")
    return ModelProviderError("OpenMinion generation failed")


def _normalize(raw: LLMResponse, request: ModelRequest) -> ModelResponse:
    if not isinstance(raw, LLMResponse):
        raise MalformedResponse("Unexpected SDK response")
    if not raw.ok or raw.error is not None:
        raise _failure(raw.error)
    if raw.empty_payload_recovered or is_provider_recovery_fallback_text(raw.output_text):
        raise MalformedResponse("SDK recovered an empty response")
    calls = []
    for call in raw.tool_calls:
        if call.status not in ("requested", "parsed") or call.error or call.depends_on:
            raise MalformedResponse("Unsupported tool proposal")
        calls.append(ModelToolCall(call.name, dict(call.arguments), call.id))
    usage = raw.usage
    total = usage.total_tokens
    if usage.total_source == "derived" and usage.input_tokens is usage.output_tokens is None:
        total = None
    response = ModelResponse(
        raw.output_text, tuple(calls),
        TokenUsage(usage.input_tokens, usage.output_tokens, total),
    )
    response.validate(request)
    return response


_dispatch_attempt = ContextVar("dispatch_attempt", default=None)


def _deadline_refusal():
    error = ModelTimeout("Deadline reached before SDK dispatch")
    error._refused_attempt = _dispatch_attempt.get()
    return error


class OpenMinionAdapter:
    def __init__(self, model: str = "oss-20b", *, provider="cortensor_portal", observe_sdk=None):
        if provider not in ("deepseek", "cortensor_portal") or (provider == "deepseek") != (model == "deepseek-flash"):
            raise ValueError("Invalid provider/model")
        self.provider = provider
        self.observe_sdk = observe_sdk
        self.model = model
        self._gate = Lock()
        self._pending = None

    async def generate(self, request: ModelRequest) -> ModelResponse:
        if not os.environ.get("DEEPSEEK_API_KEY" if self.provider == "deepseek" else "CORTENSOR_API_KEY", "").strip():
            raise ModelProviderError("Missing provider configuration")
        try:
            async with asyncio.timeout(request.timeout_seconds):
                deadline = monotonic() + request.timeout_seconds
                with self._gate:
                    if self._pending is not None:
                        raise ModelTimeout("Previous dispatch unresolved")
                    token = self._pending = object()
                started = False
                self._cancelled = False

                def dispatch():
                    nonlocal started
                    with self._gate:
                        if self._pending is not token:
                            raise ModelTimeout("Dispatch cancelled")
                        started = True
                    try:
                        return self._generate(request, deadline)
                    finally:
                        with self._gate:
                            self._pending = None

                try:
                    return await asyncio.to_thread(dispatch)
                finally:
                    with self._gate:
                        if self._pending is token:
                            self._cancelled = True
                        if not started and self._pending is token:
                            self._pending = None
        except ModelError:
            raise
        except TimeoutError:
            raise ModelTimeout("Model deadline reached") from None
        except (LLMCtlError, ProviderError) as exc:
            raise _failure(exc) from None
        except Exception:
            raise ModelProviderError("OpenMinion request failed") from None

    def _generate(self, request: ModelRequest, deadline: float) -> ModelResponse:
        # The SDK's Cortensor Portal preset uses its OpenAI-compatible transport.
        tools = [ToolSpec(name=t.name, description=t.description, input_schema=t.input_schema)
                 for t in request.tools]
        ctl = LLMCTL.from_config({
            "llmctl": {"retries": {"max_retries": 0}, "logging": {"redaction": "strict"}},
            "providers": {"openai": {
                "base_url": "https://api.deepseek.com/v1" if self.provider == "deepseek" else "https://api.cortensor.app/v1",
                "api_key_env": "DEEPSEEK_API_KEY" if self.provider == "deepseek" else "CORTENSOR_API_KEY",
            }},
            "agents": {"investigation": {"tool_policy": {
                "enable_tools": bool(tools), "allowed_tools": [t.name for t in tools],
            }}},
        })
        try:
            remaining = deadline - monotonic()
            if remaining < 1:
                raise _deadline_refusal()
            payload = LLMRequest(
                provider="openai", model=self.model,
                messages=[Message(role=m.role, content=m.content) for m in request.messages],
                tools=tools or None, tool_choice="auto" if tools else None,
                max_output_tokens=request.max_output_tokens,
                metadata={"timeout_seconds": int(remaining)},
            )
            client = ctl.client("investigation")
            if self.observe_sdk:
                self.observe_sdk(payload, self.provider)
            with self._gate:
                seconds = int(deadline - monotonic())
                if getattr(self, "_cancelled", False):
                    raise ModelTimeout("Deadline reached before SDK dispatch")
                if seconds < 1:
                    raise _deadline_refusal()
                payload.metadata["timeout_seconds"] = seconds
            return _normalize(client.call_sync(payload), request)
        finally:
            ctl.close()
