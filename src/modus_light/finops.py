"""
Modus Light — FinOps Pre-Dispatch Gateway
=========================================
Algorithmic token spend governance, per-tenant sliding-window rate limits,
exact Decimal cost accounting, and pre-dispatch Step 5 kill switches.
Halts runaway agent loops before any API call occurs.
"""

from __future__ import annotations

import collections
import math
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Deque, Dict, Optional, Tuple

from .exceptions import ReservationCeilingBreachedError, SpendCapExceededError
from .types import ModelTier

if TYPE_CHECKING:
    from .storage import KernelStore


def _validate_tokens(value: Any, label: str) -> int:
    """Coerces a token count to a non-negative finite int, or raises ValueError."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a non-negative integer, got {value!r}")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{label} must be finite, got {value!r}")
        if value != int(value):
            raise ValueError(f"{label} must be a whole number of tokens, got {value!r}")
    if value < 0:
        raise ValueError(f"{label} must be non-negative, got {value!r}")
    return int(value)


@dataclass(eq=False)
class SpendReservation:
    """Tokens held against the spend cap by an authorized, not-yet-dispatched step."""

    amount: int
    created_at: float
    tier: ModelTier = ModelTier.FLASH
    settled: bool = field(default=False)
    prompt_tokens: int = field(default=0)
    reservation_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    expires_at: Optional[float] = field(default=None)

    @property
    def max_tokens(self) -> int:
        """Output limit handed to providers after deducting the prompt."""
        return self.amount - self.prompt_tokens


class TenantRateLimiter:
    """Sliding 60-second window RPM/TPM rate limiter per FinOps instance."""

    def __init__(self, max_rpm: Optional[int] = None, max_tpm: Optional[int] = None):
        self.max_rpm = max_rpm
        self.max_tpm = max_tpm
        self._requests: Deque[Tuple[float, int]] = collections.deque()
        self._lock = threading.Lock()

    def check_and_record(self, estimated_tokens: int) -> None:
        if self.max_rpm is None and self.max_tpm is None:
            return
        now = time.monotonic()
        cutoff = now - 60.0
        with self._lock:
            while self._requests and self._requests[0][0] < cutoff:
                self._requests.popleft()
            if self.max_rpm is not None and len(self._requests) + 1 > self.max_rpm:
                raise SpendCapExceededError(
                    f"Tenant RPM limit exceeded ({len(self._requests)}/{self.max_rpm} requests/min)."
                )
            used_tokens = sum(tok for _ts, tok in self._requests)
            if self.max_tpm is not None and used_tokens + estimated_tokens > self.max_tpm:
                raise SpendCapExceededError(
                    f"Tenant TPM limit exceeded ({used_tokens + estimated_tokens}/{self.max_tpm} tokens/min)."
                )
            self._requests.append((now, estimated_tokens))


class FinOpsGateway:
    """
    FinOps Pre-Dispatch Gateway:
    Monitors token burn atomically (in-process or SQLite WAL BEGIN IMMEDIATE)
    and trips a hard kill switch before any over-cap API call occurs.
    """

    # Blended costs per 1,000 tokens (preserved for baseline accounting consistency)
    TIER_PRICING = {
        ModelTier.FLASH_LITE: 0.0001,  # $0.10 / 1M
        ModelTier.FLASH: 0.0004,       # $0.40 / 1M
        ModelTier.PRO: 0.0050,         # $5.00 / 1M
    }

    # Unweighted Decimal split pricing per 1,000 tokens (input, output)
    TIER_SPLIT_PRICING: Dict[ModelTier, Tuple[Decimal, Decimal]] = {
        ModelTier.FLASH_LITE: (Decimal("0.0001"), Decimal("0.0004")),
        ModelTier.FLASH: (Decimal("0.0003"), Decimal("0.0025")),
        ModelTier.PRO: (Decimal("0.00125"), Decimal("0.0100")),
    }

    DEFAULT_RESERVATION_TTL_SECONDS = 300.0

    def __init__(
        self,
        spend_cap_tokens: int = 50000,
        enforce_reservation_ceiling: bool = True,
        store: Optional["KernelStore"] = None,
        tenant_id: str = "default",
        reservation_ttl_seconds: Optional[float] = None,
        max_rpm: Optional[int] = None,
        max_tpm: Optional[int] = None,
    ):
        self.spend_cap_tokens = _validate_tokens(spend_cap_tokens, "spend_cap_tokens")
        self.enforce_reservation_ceiling = enforce_reservation_ceiling
        self._store = store
        self._tenant_id = tenant_id
        env_ttl = (os.environ.get("MODUS_RESERVATION_TTL_SECONDS") or "").strip()
        self.reservation_ttl_seconds = float(
            reservation_ttl_seconds
            if reservation_ttl_seconds is not None
            else (env_ttl or self.DEFAULT_RESERVATION_TTL_SECONDS)
        )
        env_rpm = (os.environ.get("MODUS_MAX_RPM") or "").strip()
        env_tpm = (os.environ.get("MODUS_MAX_TPM") or "").strip()
        eff_rpm = max_rpm if max_rpm is not None else (int(env_rpm) if env_rpm.isdigit() else None)
        eff_tpm = max_tpm if max_tpm is not None else (int(env_tpm) if env_tpm.isdigit() else None)
        self.rate_limiter = TenantRateLimiter(max_rpm=eff_rpm, max_tpm=eff_tpm)

        self._ceiling_breaches = 0
        self._spent_tokens = 0
        self._reserved_tokens = 0
        self._total_requests = 0
        self._tokens_saved_estimate = 0
        self._last_tier = ModelTier.FLASH
        self._spend_usd = Decimal("0")
        self._savings_usd = Decimal("0")
        self._lock = threading.Lock()
        if self._store is not None:
            self._store.finops_ensure_tenant(self._tenant_id, self.spend_cap_tokens)

    def _decimal_price_for(self, tier: ModelTier) -> Decimal:
        return Decimal(str(self.TIER_PRICING[tier]))

    def _read_sqlite_state(self) -> Dict[str, Any]:
        if self._store is None:
            return {}
        return self._store.finops_read_ledger(self._tenant_id, time.time())

    def reclaim_expired_reservations(self) -> int:
        """Releases any expired ACTIVE reservations held by dead workers."""
        if self._store is None:
            return 0
        return self._store.finops_reclaim_expired(self._tenant_id, time.time())

    @property
    def current_spend(self) -> int:
        """Tokens consumed plus active tokens reserved."""
        if self._store is not None:
            row = self._read_sqlite_state()
            return int(row.get("spent_tokens", 0)) + int(row.get("reserved_tokens", 0))
        with self._lock:
            return self._spent_tokens + self._reserved_tokens

    @property
    def remaining_budget(self) -> int:
        return max(0, self.spend_cap_tokens - self.current_spend)

    def pre_dispatch_check(self, estimated_tokens: int) -> bool:
        """Evaluates token budget BEFORE dispatching requests to LLMs."""
        estimated_tokens = _validate_tokens(estimated_tokens, "estimated_tokens")
        current = self.current_spend
        if current + estimated_tokens > self.spend_cap_tokens:
            raise SpendCapExceededError(
                f"Step 5 FinOps Kill Switch Tripped: Adding {estimated_tokens} tokens "
                f"exceeds spend cap of {self.spend_cap_tokens} (Current: {current}). "
                f"Refused before dispatch; this step spends nothing."
            )
        return True

    def reserve(
        self,
        estimated_tokens: int,
        tier: ModelTier = ModelTier.FLASH,
        prompt_tokens: int = 0,
        ttl_seconds: Optional[float] = None,
    ) -> SpendReservation:
        """Atomically reserves estimated tokens against the spend cap."""
        estimated_tokens = _validate_tokens(estimated_tokens, "estimated_tokens")
        prompt_tokens = _validate_tokens(prompt_tokens, "prompt_tokens")
        if prompt_tokens >= estimated_tokens and prompt_tokens > 0:
            raise ValueError(
                f"prompt_tokens ({prompt_tokens}) leaves no generation budget "
                f"within estimated_tokens ({estimated_tokens}); raise the estimate "
                f"or shorten the prompt"
            )
        now = time.time()
        ttl = float(ttl_seconds if ttl_seconds is not None else self.reservation_ttl_seconds)
        res_id = uuid.uuid4().hex

        if self._store is not None:
            self.pre_dispatch_check(estimated_tokens)
            self.rate_limiter.check_and_record(estimated_tokens)
            ok, current = self._store.finops_reserve_atomic(
                tenant_id=self._tenant_id,
                spend_cap_tokens=self.spend_cap_tokens,
                reservation_id=res_id,
                amount=estimated_tokens,
                prompt_tokens=prompt_tokens,
                tier=tier.value,
                now=now,
                ttl_seconds=ttl,
            )
            if not ok:
                raise SpendCapExceededError(
                    f"Step 5 FinOps Kill Switch Tripped: Adding {estimated_tokens} tokens "
                    f"exceeds spend cap of {self.spend_cap_tokens} (Current: {current}). "
                    f"Refused before dispatch; this step spends nothing."
                )
            with self._lock:
                self._last_tier = tier
            return SpendReservation(
                amount=estimated_tokens,
                created_at=now,
                tier=tier,
                prompt_tokens=prompt_tokens,
                reservation_id=res_id,
                expires_at=now + ttl,
            )

        with self._lock:
            current = self._spent_tokens + self._reserved_tokens
            if current + estimated_tokens > self.spend_cap_tokens:
                raise SpendCapExceededError(
                    f"Step 5 FinOps Kill Switch Tripped: Adding {estimated_tokens} tokens "
                    f"exceeds spend cap of {self.spend_cap_tokens} (Current: {current}). "
                    f"Refused before dispatch; this step spends nothing."
                )
            self.rate_limiter.check_and_record(estimated_tokens)
            self._reserved_tokens += estimated_tokens
            self._last_tier = tier
            return SpendReservation(
                amount=estimated_tokens,
                created_at=now,
                tier=tier,
                prompt_tokens=prompt_tokens,
                reservation_id=res_id,
                expires_at=now + ttl,
            )

    def commit_spend(
        self,
        actual_tokens: int,
        reservation: Optional[SpendReservation] = None,
        tokens_saved: int = 0,
        tier: Optional[ModelTier] = None,
    ) -> int:
        """Records verified token consumption and settles the matching reservation."""
        actual_tokens = _validate_tokens(actual_tokens, "actual_tokens")
        tokens_saved = _validate_tokens(tokens_saved, "tokens_saved")

        if reservation is not None and reservation.settled:
            raise ValueError(
                "this reservation has already been settled; a reservation is a "
                "one-shot claim on the budget and cannot be committed twice"
            )

        effective_tier = (
            reservation.tier if reservation is not None else (tier or self._last_tier)
        )
        price = self._decimal_price_for(effective_tier)

        if self._store is not None:
            res = self._store.finops_commit_atomic(
                tenant_id=self._tenant_id,
                reservation_id=reservation.reservation_id if reservation else None,
                reservation_amount=reservation.amount if reservation else 0,
                actual_tokens=actual_tokens,
                tokens_saved=tokens_saved,
                tier=effective_tier.value,
                price_per_1k=price,
                enforce_ceiling=self.enforce_reservation_ceiling,
                now=time.time(),
            )
            if res.get("inactive_status"):
                raise ValueError(
                    f"Cannot commit spend against reservation in status {res['inactive_status']}"
                )
            if reservation is not None:
                reservation.settled = True
            if res.get("breached"):
                breaches = int(res.get("ceiling_breaches", 1))
                raise ReservationCeilingBreachedError(
                    f"Reservation ceiling breached: the step settled at {actual_tokens} "
                    f"tokens against a granted ceiling of {reservation.amount}. The spend "
                    f"is recorded, and `ceiling_breaches` is now "
                    f"{breaches}. Pass `reservation.max_tokens` to the "
                    f"provider as its output limit so the ceiling binds the call itself."
                )
            with self._lock:
                self._last_tier = effective_tier
            return int(res.get("spent_tokens", 0))

        if (
            self.enforce_reservation_ceiling
            and reservation is not None
            and actual_tokens > reservation.amount
        ):
            with self._lock:
                reservation.settled = True
                self._reserved_tokens = max(0, self._reserved_tokens - reservation.amount)
                self._spent_tokens += actual_tokens
                self._total_requests += 1
                self._ceiling_breaches += 1
                self._spend_usd += (Decimal(actual_tokens) / Decimal(1000)) * price
                breaches = self._ceiling_breaches
            raise ReservationCeilingBreachedError(
                f"Reservation ceiling breached: the step settled at {actual_tokens} "
                f"tokens against a granted ceiling of {reservation.amount}. The spend "
                f"is recorded, and `ceiling_breaches` is now "
                f"{breaches}. Pass `reservation.max_tokens` to the "
                f"provider as its output limit so the ceiling binds the call itself."
            )

        with self._lock:
            if reservation is not None:
                released = reservation.amount
                reservation.settled = True
            else:
                released = min(self._reserved_tokens, actual_tokens)

            self._reserved_tokens = max(0, self._reserved_tokens - released)
            self._spent_tokens += actual_tokens
            self._total_requests += 1
            self._tokens_saved_estimate += tokens_saved
            self._last_tier = effective_tier

            self._spend_usd += (Decimal(actual_tokens) / Decimal(1000)) * price
            self._savings_usd += (Decimal(tokens_saved) / Decimal(1000)) * price
            return self._spent_tokens

    def release(self, reservation: SpendReservation) -> None:
        """Releases a reservation back to the budget safely."""
        if reservation.settled:
            return
        reservation.settled = True
        if self._store is not None:
            self._store.finops_release_atomic(
                self._tenant_id, reservation.reservation_id, reservation.amount, time.time()
            )
            return
        with self._lock:
            self._reserved_tokens = max(0, self._reserved_tokens - reservation.amount)

    def recommend_tier(self, prompt_tokens: int, requires_deep_planning: bool = False) -> ModelTier:
        """QoS Model Arbitrage: chooses cost-optimal model tier."""
        if requires_deep_planning or prompt_tokens > 4000:
            return ModelTier.PRO
        elif prompt_tokens <= 500:
            return ModelTier.FLASH_LITE
        else:
            return ModelTier.FLASH

    def get_finops_summary(self) -> Dict[str, Any]:
        """Returns live financial telemetry (authoritative from SQLite when enabled)."""
        if self._store is not None:
            row = self._read_sqlite_state()
            spent = int(row.get("spent_tokens", 0))
            reserved = int(row.get("reserved_tokens", 0))
            reqs = int(row.get("total_requests", 0))
            saved = int(row.get("tokens_saved_estimate", 0))
            breaches = int(row.get("ceiling_breaches", 0))
            tier = ModelTier(row.get("last_tier", "flash"))
            est_cost = Decimal(str(row.get("spend_usd", 0.0)))
            est_saved = Decimal(str(row.get("savings_usd", 0.0)))
        else:
            with self._lock:
                spent = self._spent_tokens
                reserved = self._reserved_tokens
                reqs = self._total_requests
                saved = self._tokens_saved_estimate
                breaches = self._ceiling_breaches
                tier = self._last_tier
                est_cost = self._spend_usd
                est_saved = self._savings_usd

        remaining = max(0, self.spend_cap_tokens - (spent + reserved))
        overdraft_tokens = max(0, spent - self.spend_cap_tokens)
        overdraft_usd = (
            Decimal(overdraft_tokens) / Decimal(1000)
        ) * self._decimal_price_for(tier)
        return {
            "spend_cap_tokens": self.spend_cap_tokens,
            "consumed_tokens": spent,
            "reserved_tokens": reserved,
            "remaining_tokens": remaining,
            "total_requests": reqs,
            "tokens_saved_estimate": saved,
            "last_tier": tier.value,
            "estimated_spend_usd": float(round(est_cost, 6)),
            "estimated_savings_usd": float(round(est_saved, 6)),
            "overdraft_tokens": overdraft_tokens,
            "overdraft_amount": float(round(overdraft_usd, 6)),
            "ceiling_breaches": breaches,
        }
