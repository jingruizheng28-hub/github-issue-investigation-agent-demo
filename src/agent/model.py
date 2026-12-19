"""Provider-independent model boundary. Tool calls are proposals only."""

from dataclasses import dataclass
from typing import Literal, Protocol


class ModelError(Exception):
    """A sanitized failure safe to show to the caller."""


class ModelTimeout(ModelError):
    pass


class ModelRateLimited(ModelError):
    pass


class ModelProviderError(ModelError):
    pass


class MalformedResponse(ModelError):
    pass


@dataclass(frozen=True)
class ModelMessage:
    role: Literal["system", "user", "assistant"]
    content: str


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    input_schema: dict[str, object]


@dataclass(frozen=True)
class ModelRequest:
    messages: tuple[ModelMessage, ...]
    tools: tuple[ToolDefinition, ...]
    timeout_seconds: int
    max_output_tokens: int


@dataclass(frozen=True)
class ModelToolCall:
    name: str
    arguments: dict[str, object]
    call_id: str | None = None


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None


@dataclass(frozen=True)
class ModelResponse:
    text: str
    tool_calls: tuple[ModelToolCall, ...] = ()
    usage: TokenUsage = TokenUsage()

    def validate(self, request: ModelRequest) -> None:
        if not isinstance(self.text, str) or not isinstance(self.tool_calls, tuple):
            raise MalformedResponse("Invalid response fields")
        if not self.text.strip() and not self.tool_calls:
            raise MalformedResponse("Empty model response")
        if not isinstance(self.usage, TokenUsage):
            raise MalformedResponse("Invalid usage")
        for count in (self.usage.input_tokens, self.usage.output_tokens, self.usage.total_tokens):
            if count is not None and (type(count) is not int or count < 0):
                raise MalformedResponse("Invalid token count")
        if (self.usage.output_tokens or 0) > request.max_output_tokens:
            raise MalformedResponse("Output token limit exceeded")
        names = {tool.name for tool in request.tools}
        for call in self.tool_calls:
            if (not isinstance(call, ModelToolCall) or not isinstance(call.name, str)
                    or call.name not in names or not isinstance(call.arguments, dict)
                    or (call.call_id is not None and not isinstance(call.call_id, str))):
                raise MalformedResponse("Invalid or unoffered tool call")


class ModelAdapter(Protocol):
    async def generate(self, request: ModelRequest) -> ModelResponse: ...
