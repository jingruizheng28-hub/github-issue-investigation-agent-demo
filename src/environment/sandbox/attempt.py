"""Per-call binding between the catalog and its sandbox. No persistent authorization."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import math

from .model import RUN_TESTS, Fault


def remaining(provider, task_id, maximum):
    if provider is None:
        return maximum
    try:
        value = provider(task_id)
        if (type(value) not in (int, float) or value < 0
                or type(value) is float and not math.isfinite(value)):
            raise ValueError
    except Exception:
        raise Fault("BUDGET_UNAVAILABLE", "Task time unavailable") from None
    return min(value, maximum)


@dataclass
class Attempt:
    snapshot: object
    group: object
    end: float
    claimed: bool = False
    execution_id: str | None = None
    started: bool | None = False
    receipt: object = None
    fingerprint: bytes | None = None

    @staticmethod
    def digest(receipt):
        # The six-field dataclass is frozen but its two dictionaries are mutable.
        raw = json.dumps((receipt.data, receipt.output), separators=(",", ":"),
                         ensure_ascii=False, allow_nan=False)
        return hashlib.sha256(raw.encode("utf-8")).digest()

    def seal(self, receipt):
        self.receipt = receipt
        self.fingerprint = self.digest(receipt)

    def claim(self, task_id, operation, image_id, plan):
        if (self.claimed or task_id != self.snapshot.task_id or operation != RUN_TESTS
                or image_id != self.group.image_id or plan is not self.group.plan):
            raise Fault("INVALID_PLAN", "Unexpected sandbox dispatch", rejected=True)
        self.claimed = True


current = ContextVar("catalog_attempt", default=None)


@contextmanager
def bind(attempt):
    token = current.set(attempt)
    try:
        yield
    finally:
        current.reset(token)
