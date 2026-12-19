"""Task-scoped time and test quotas."""

import time
from collections.abc import Callable
from dataclasses import dataclass
from math import floor
from threading import Lock


class ModelBudgetExceeded(RuntimeError):
    """No model generation can be admitted within the task limits."""


@dataclass(frozen=True)
class BudgetConfig:
    task_timeout_seconds: int = 120
    finalization_reserve_seconds: int = 20
    test_timeout_seconds: int = 15
    max_test_runs: int = 2
    max_tool_output_chars: int = 4000
    model_timeout_seconds: int = 30
    max_model_calls: int = 8
    input_token_target: int = 40000
    max_output_tokens: int = 1500


class BudgetState:
    """Create one budget at task acceptance, before any initialization calls."""

    def __init__(
        self,
        config: BudgetConfig = BudgetConfig(),
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self._clock = clock
        self.started_monotonic = clock()
        self.deadline_monotonic = self.started_monotonic + config.task_timeout_seconds
        self._reserved = 0
        self._consumed = 0
        self._model_calls = 0
        self._model_lock = Lock()

    @property
    def model_calls(self) -> int:
        return self._model_calls

    def begin_model_call(self) -> tuple[int, int, float]:
        """Charge one attempt and return timeout, output limit and monotonic cutoff."""
        with self._model_lock:
            if self._model_calls >= min(8, self.config.max_model_calls):
                raise ModelBudgetExceeded("Model call limit reached")
            started = self._clock()
            seconds = floor(min(30, self.config.model_timeout_seconds, self.usable_seconds()))
            tokens = min(1500, self.config.max_output_tokens)
            if seconds < 1 or tokens < 1:
                raise ModelBudgetExceeded("Insufficient generation budget")
            self._model_calls += 1
            return seconds, tokens, started + seconds

    def model_call_expired(self, cutoff: float) -> bool:
        return self._clock() >= cutoff

    def remaining_seconds(self) -> float:
        return max(0.0, self.deadline_monotonic - self._clock())

    def usable_seconds(self) -> float:
        return max(0.0, self.remaining_seconds() - self.config.finalization_reserve_seconds)

    def effective_test_timeout(self) -> int:
        limit = min(15, self.config.test_timeout_seconds, self.usable_seconds())
        return max(0, floor(limit))

    def is_expired(self) -> bool:
        return self.remaining_seconds() == 0

    @property
    def consumed_test_runs(self) -> int:
        return self._consumed

    @property
    def reserved_test_slots(self) -> int:
        return self._reserved

    @property
    def available_test_slots(self) -> int:
        return self.config.max_test_runs - self._reserved - self._consumed

    def reserve_test_slot(self) -> bool:
        """Reserve quota only. Runtime must recheck effective_test_timeout before dispatch."""
        if self._reserved or self.available_test_slots <= 0:
            return False
        if self.effective_test_timeout() == 0:
            return False
        self._reserved = 1
        return True

    def settle_test_slot(self, *, started: bool) -> None:
        """Charge one started group regardless of outcome or elapsed time."""
        if not self._reserved:
            raise RuntimeError("No outstanding test slot reservation")
        self._reserved = 0
        if started:
            self._consumed += 1
