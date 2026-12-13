"""Per-run request and token budget for scheduled completion investigation."""

from __future__ import annotations

from dataclasses import dataclass


class BudgetExhausted(RuntimeError):
    """The run has used its configured request or token allowance."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def estimate_tokens(text: str) -> int:
    """Conservative local estimate; no provider tokenizer is called."""
    if not isinstance(text, str) or not text:
        return 0
    return max(1, (len(text) + 3) // 4)


@dataclass
class InvestigationBudget:
    max_requests: int = 20
    max_tokens: int = 20_000
    requests: int = 0
    tokens: int = 0

    def __post_init__(self) -> None:
        for name in ("max_requests", "max_tokens", "requests", "tokens"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if self.max_requests < 1 or self.max_tokens < 1:
            raise ValueError("Investigation budget limits must be positive")

    def consume(self, tokens: int = 0) -> None:
        if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0:
            raise ValueError("tokens must be a non-negative integer")
        if self.requests + 1 > self.max_requests:
            raise BudgetExhausted("request_budget_exhausted")
        if self.tokens + tokens > self.max_tokens:
            raise BudgetExhausted("token_budget_exhausted")
        self.requests += 1
        self.tokens += tokens

    def snapshot(self) -> dict[str, int]:
        return {
            "requests": self.requests,
            "max_requests": self.max_requests,
            "tokens": self.tokens,
            "max_tokens": self.max_tokens,
            "requests_remaining": max(0, self.max_requests - self.requests),
            "tokens_remaining": max(0, self.max_tokens - self.tokens),
        }
