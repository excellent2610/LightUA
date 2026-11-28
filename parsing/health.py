from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from threading import Lock


@dataclass(slots=True)
class ParserHealth:
    enabled: bool = True
    state: str = "degraded"
    last_success_at: datetime | None = None
    last_error: str | None = None
    consecutive_errors: int = 0
    consecutive_successes: int = 0
    average_response_ms: float = 0.0
    successful_requests: int = 0
    invalid_results: int = 0
    stale_results: int = 0
    next_check_at: datetime | None = None
    failover_reason: str | None = None
    last_recovered_at: datetime | None = None
    retry_after_at: datetime | None = None
    _recovery_confirmation_required: bool = field(default=False, init=False, repr=False)
    _lock: Lock = field(default_factory=Lock, init=False, repr=False, compare=False)

    def record_success(
        self,
        response_ms: float,
        now: datetime,
        recovery_threshold: int = 3,
    ) -> None:
        with self._lock:
            self.last_success_at = now
            self.retry_after_at = None
            self.consecutive_successes += 1
            self.successful_requests += 1
            self.average_response_ms = (
                (self.average_response_ms * (self.successful_requests - 1) + response_ms)
                / self.successful_requests
            )
            if self._recovery_confirmation_required:
                if self.consecutive_successes >= recovery_threshold:
                    self.state = "healthy"
                    self.last_error = None
                    self.last_recovered_at = now
                    self.failover_reason = None
                    self._recovery_confirmation_required = False
                else:
                    self.state = "recovering"
            else:
                self.state = "healthy"
                self.last_error = None
            if self.state == "healthy":
                self.consecutive_errors = 0

    def record_error(self, error: str, retry_after_at: datetime | None = None) -> None:
        with self._lock:
            self.last_error = error
            self.retry_after_at = retry_after_at
            self.consecutive_errors += 1
            self.consecutive_successes = 0
            self._recovery_confirmation_required = True
            self.state = "unavailable" if self.consecutive_errors >= 3 else "degraded"

    def record_invalid_data(self, error: str) -> None:
        with self._lock:
            self.last_error = error
            self.consecutive_errors += 1
            self.consecutive_successes = 0
            self.invalid_results += 1
            self._recovery_confirmation_required = True
            self.state = "unavailable" if self.consecutive_errors >= 3 else "degraded"

    def record_stale_data(self, error: str) -> None:
        with self._lock:
            self.last_error = error
            self.consecutive_errors += 1
            self.consecutive_successes = 0
            self.stale_results += 1
            self._recovery_confirmation_required = True
            self.state = "unavailable" if self.consecutive_errors >= 3 else "degraded"

    def record_unsupported(self, reason: str) -> None:
        with self._lock:
            self.state = "unsupported"
            self.last_error = reason
            self.next_check_at = None
            self.consecutive_successes = 0
            self.consecutive_errors = 0
            self._recovery_confirmation_required = False

    def status(self) -> str:
        with self._lock:
            if not self.enabled:
                return "disabled"
            return self.state
