"""Unified Gemini API key resolver with automatic Paid -> Free fallback.

Priority order:
1. GEMINI_API_KEY (billed / paid key — always tried first when credits are available)
2. GEMINI_API_KEY_FREE (or GEMINI_FREE_API_KEY — free-tier fallback whenever the
   paid key returns 402 payment_required / depleted credits / 429 quota exhausted,
   or when GEMINI_API_KEY is unset).

Once the paid key hits a credit/billing/quota depletion error during a run,
subsequent calls in the same process switch straight to the free key without
wasting extra round-trips.
"""
from __future__ import annotations

import os
import re
from typing import Callable, TypeVar

T = TypeVar("T")

_PAID_KEY_EXHAUSTED = False

_CREDIT_OR_QUOTA_RE = re.compile(
    r"(?:\b402\b|\b429\b|payment_required|prepayment\s+credits|credits?\s+(?:are\s+)?depleted|"
    r"resource_exhausted|quota|rate[\s_-]?limit|billing|limit:\s*0|insufficient\s+(?:funds|credits))",
    re.IGNORECASE,
)


def is_gemini_credit_or_quota_error(exc: BaseException | str) -> bool:
    """Return True if an exception or message indicates depleted credits, billing block, or quota exhaustion."""
    status_code = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if status_code in (402, 429):
        return True
    return bool(_CREDIT_OR_QUOTA_RE.search(str(exc or "")))


def get_gemini_key_chain(*, include_exhausted_paid: bool = False) -> list[tuple[str, str]]:
    """Return ordered (tier_label, api_key) pairs: [('paid', ...), ('free', ...)]."""
    paid = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    free = (
        os.getenv("GEMINI_API_KEY_FREE")
        or os.getenv("GEMINI_FREE_API_KEY")
        or ""
    ).strip()

    chain: list[tuple[str, str]] = []
    if paid and (include_exhausted_paid or not _PAID_KEY_EXHAUSTED):
        chain.append(("paid", paid))
    if free and free != paid:
        chain.append(("free", free))
    return chain


def mark_paid_key_exhausted(reason: str = "") -> None:
    """Mark the paid GEMINI_API_KEY as exhausted for the remainder of this process."""
    global _PAID_KEY_EXHAUSTED
    if not _PAID_KEY_EXHAUSTED:
        _PAID_KEY_EXHAUSTED = True
        short = (reason or "credit/quota error")[:180].replace("\n", " ")
        print(
            f"[gemini] Paid GEMINI_API_KEY depleted/quota-limited ({short}) — "
            "switching directly to GEMINI_API_KEY_FREE.",
            flush=True,
        )


def reset_paid_key_state() -> None:
    """Reset in-process paid-key exhaustion state (for unit tests)."""
    global _PAID_KEY_EXHAUSTED
    _PAID_KEY_EXHAUSTED = False


def has_any_gemini_key() -> bool:
    return bool(get_gemini_key_chain(include_exhausted_paid=True))


def run_with_gemini_keys(
    fn: Callable[[str, str], T],
    *,
    context: str = "gemini",
) -> T:
    """Execute fn(api_key, tier) trying paid GEMINI_API_KEY first, then GEMINI_API_KEY_FREE on credit/quota failure."""
    chain = get_gemini_key_chain()
    if not chain:
        raise RuntimeError(
            "Missing Gemini API key: set GEMINI_API_KEY (billed) and/or GEMINI_API_KEY_FREE (free fallback)."
        )

    last_exc: Exception | None = None
    for idx, (tier, api_key) in enumerate(chain):
        try:
            return fn(api_key, tier)
        except Exception as exc:
            last_exc = exc
            has_next = idx + 1 < len(chain)
            if tier == "paid" and is_gemini_credit_or_quota_error(exc):
                mark_paid_key_exhausted(str(exc))
                if has_next:
                    continue
            elif has_next and is_gemini_credit_or_quota_error(exc):
                print(
                    f"[gemini:{context}] Key tier={tier} hit quota/credit limit; trying next fallback key.",
                    flush=True,
                )
                continue
            raise

    assert last_exc is not None
    raise last_exc
