"""Scripted offline model. Each request consumes exactly one scripted reply."""

from agent.model import ModelError, ModelRequest, ModelResponse


class FakeModel:
    def __init__(self, *replies: ModelResponse | ModelError):
        self.requests: list[ModelRequest] = []
        self.replies = iter(replies)

    async def generate(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        reply = next(self.replies)
        if isinstance(reply, ModelError):
            raise reply
        return reply
