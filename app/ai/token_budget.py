"""Conservative admission and provider-reported usage for a single logical run."""

import os
from contextvars import ContextVar
from threading import Lock

ACTIVE_TOKEN_MEASUREMENT: ContextVar[dict[str, int] | None] = ContextVar(
    "model_token_measurement", default=None
)


class BudgetExceededError(RuntimeError):
    """No additional provider request can be admitted."""


class TokenBudget:
    def __init__(self, limit=None, *, previous=None):
        self.limit = limit if limit is not None else int(os.getenv("MAX_TOKENS_PER_RUN", "80000"))
        if self.limit <= 0:
            raise ValueError("MAX_TOKENS_PER_RUN must be positive")
        previous = previous or {}
        self.prompt = previous.get("prompt_tokens", 0)
        self.completion = previous.get("completion_tokens", 0)
        self.estimate = previous.get("unconfirmed_tokens", 0)
        self.requests = previous.get("provider_requests", 0)
        self._lock = Lock()
        self._exhausted = False

    def _used(self):
        return self.prompt + self.completion + self.estimate

    @property
    def exhausted(self):
        with self._lock:
            return self._exhausted

    def reserve(self, inputs, output_cap):
        # UTF-8 bytes deliberately overestimate common tokenizers. Margin covers framing.
        estimated = sum(len(text.encode("utf-8")) for text in inputs) + 512 + output_cap
        with self._lock:
            if self._exhausted or self._used() + estimated > self.limit:
                self._exhausted = True
                raise BudgetExceededError("Token budget cannot admit another provider request")
            self.estimate += estimated
            self.requests += 1
            measurement = ACTIVE_TOKEN_MEASUREMENT.get()
            if measurement is not None:
                measurement["unconfirmed_tokens"] += estimated
                measurement["provider_requests"] += 1
        return estimated

    def settle(self, reserved, response, *, embedding=False):
        usage = response.get("usage") if isinstance(response, dict) else None
        if not isinstance(usage, dict):
            return
        prompt = usage.get("prompt_tokens", usage.get("total_tokens") if embedding else None)
        completion = 0 if embedding else usage.get("completion_tokens")
        if any(type(n) is not int or n < 0 for n in (prompt, completion)):
            return
        with self._lock:
            self.estimate -= reserved
            self.prompt += prompt
            self.completion += completion
            measurement = ACTIVE_TOKEN_MEASUREMENT.get()
            if measurement is not None:
                measurement["prompt_tokens"] += prompt
                measurement["completion_tokens"] += completion
                measurement["unconfirmed_tokens"] -= reserved
            if self._used() > self.limit:
                self._exhausted = True
                raise BudgetExceededError("Provider-reported usage exceeded the run token budget")

    def resource_usage(self):
        with self._lock:
            return {
                "prompt_tokens": self.prompt,
                "completion_tokens": self.completion,
                "unconfirmed_tokens": self.estimate,
                "charged_against_budget": self._used(),
                "provider_requests": self.requests,
                "max_tokens_per_run": self.limit,
            }

    def measure_call(self, measurement):
        with self._lock:
            return measurement.copy()


ACTIVE_TOKEN_BUDGET: ContextVar[TokenBudget | None] = ContextVar(
    "active_model_token_budget", default=None
)
