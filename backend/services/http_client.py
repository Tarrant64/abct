"""
Shared HTTP Client Pool

Provides a persistent pool of httpx.AsyncClient instances with connection keep-alive,
retry logic with exponential backoff, and graceful shutdown.

Usage:
    from services.http_client import get_client, fetch_with_retry, blockfrost_fetch

    # Get a persistent client (created once, reused across calls)
    client = get_client("coingecko", timeout=30.0)
    response = await client.get("https://api.coingecko.com/api/v3/ping")

    # With automatic retry on transient failures
    response = await fetch_with_retry(client, "GET", "https://api.coingecko.com/api/v3/simple/price", params={...})

    # Blockfrost with automatic RYO -> external fallback
    response = await blockfrost_fetch("/addresses/{address}", headers={"project_id": key})
"""

import httpx
import asyncio
import logging
from typing import Dict, Optional, Set

logger = logging.getLogger(__name__)

# httpx logs one INFO line per request including the full URL — which leaks
# tokened image URLs and API-key query strings into the logs and drowns the
# useful lines. Warnings and errors still come through.
logging.getLogger("httpx").setLevel(logging.WARNING)

# Connection pool limits shared by all clients
_default_limits = httpx.Limits(
    max_connections=20,
    max_keepalive_connections=10,
    keepalive_expiry=300
)

# Registry of named clients
_clients: Dict[str, httpx.AsyncClient] = {}


def get_client(
    name: str,
    timeout: float = 30.0,
    headers: Optional[Dict[str, str]] = None
) -> httpx.AsyncClient:
    """
    Return (or create) a persistent httpx.AsyncClient for the given name.

    Args:
        name: Unique name for this client (e.g. "coingecko", "blockfrost").
        timeout: Default request timeout in seconds.
        headers: Optional default headers applied to every request from this client.

    Returns:
        A long-lived httpx.AsyncClient instance.
    """
    if name not in _clients:
        _clients[name] = httpx.AsyncClient(
            timeout=timeout,
            limits=_default_limits,
            headers=headers or {},
        )
        logger.debug(f"Created HTTP client '{name}' (timeout={timeout}s)")
    return _clients[name]


async def fetch_with_retry(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_retries: int = 3,
    backoff_base: float = 1.0,
    retry_statuses: Optional[Set[int]] = None,
    **kwargs
) -> httpx.Response:
    """
    Make an HTTP request with automatic retry and exponential backoff.

    Args:
        client: The httpx.AsyncClient to use.
        method: HTTP method (GET, POST, etc.).
        url: Target URL.
        max_retries: Maximum number of retry attempts.
        backoff_base: Base delay in seconds (doubles each retry).
        retry_statuses: HTTP status codes that trigger a retry.
            Defaults to {429, 500, 502, 503, 504}.
        **kwargs: Additional keyword arguments passed to client.request().

    Returns:
        The httpx.Response from the successful (or final) attempt.

    Raises:
        The last exception if all retries are exhausted.
    """
    if retry_statuses is None:
        retry_statuses = {429, 500, 502, 503, 504}

    last_exc: Optional[Exception] = None

    for attempt in range(max_retries + 1):
        try:
            response = await client.request(method, url, **kwargs)

            if response.status_code not in retry_statuses or attempt == max_retries:
                return response

            # Retryable status code - back off and try again
            delay = backoff_base * (2 ** attempt)
            logger.warning(
                f"HTTP {response.status_code} from {_redact_url(url)} (attempt {attempt + 1}/{max_retries + 1}), "
                f"retrying in {delay:.1f}s"
            )
            await asyncio.sleep(delay)

        except (httpx.ConnectError, httpx.ReadTimeout, httpx.WriteTimeout,
                httpx.PoolTimeout, httpx.ConnectTimeout) as exc:
            last_exc = exc
            if attempt == max_retries:
                raise

            delay = backoff_base * (2 ** attempt)
            logger.warning(
                f"HTTP error {type(exc).__name__} for {_redact_url(url)} (attempt {attempt + 1}/{max_retries + 1}), "
                f"retrying in {delay:.1f}s"
            )
            await asyncio.sleep(delay)

    # Should not reach here, but just in case
    if last_exc:
        raise last_exc
    raise RuntimeError("fetch_with_retry: unexpected state")


_FALLBACK_STATUSES = {500, 502, 503, 504}

# Global Blockfrost pacing (reworked after the 2026-07-12 P3 rollback, D3).
# The first design — semaphore(8) with 429-backoff sleeps held UNDER the
# semaphore — caused head-of-line blocking: a full rescan queued hundreds of
# requests behind sleeping slots, pushing refresh=true past the 60 s proxy
# window while ACTUAL 429s rose to 522 (retries tripled request pressure).
#
# Current design: a token bucket sized under Blockfrost's advertised limits
# (their burst ~500 with 10 req/s refill; we run 180 burst / 9 req/s: a full
# rescan of ~520 requests completes in ~(520-180)/9 = 38 s worst case, under
# the ~45 s refresh budget with near-zero 429s, and even against a DEGRADED
# server with a 100-request burst the overshoot stays under ~100 429s). On any 429 the bucket is
# PENALIZED to empty, dropping every caller to refill pace (slower than the
# server refill, so pressure drains). Retry sleeps never hold the
# concurrency semaphore. Clock and sleep are injectable (_bf_monotonic /
# _bf_sleep) for deterministic latency-budget tests.
import time as _time

_bf_monotonic = _time.monotonic
_bf_sleep = asyncio.sleep

_BLOCKFROST_BUCKET_CAPACITY = 250.0
_BLOCKFROST_BUCKET_REFILL = 50.0  # tokens/second (Iagon Insight allows 1,000 req / 10s = 100 RPS)
_BLOCKFROST_429_RETRIES = 2
_BLOCKFROST_429_BACKOFF = 1.0  # seconds, doubled per retry

# Concurrency cap protects local sockets only (httpx pool is 20); pacing is
# the bucket's job
_blockfrost_semaphore = asyncio.Semaphore(12)
_blockfrost_stats = {"requests": 0, "throttled_429": 0, "credits_charged": 0}
_iagon_quota_state: Dict[str, Optional[int]] = {
    "credits_remaining": None,
    "last_credits_charged": None,
    "ratelimit_limit": None,
    "ratelimit_remaining": None,
}
_IAGON_AUTH_COOLDOWN_S = 60.0
_iagon_auth_failure: Dict[str, Optional[float]] = {
    "until": None,
    "key_hash": None,
    "status": None,
}


def _auth_key_fingerprint(headers: Optional[Dict[str, str]]) -> str:
    """Short non-reversible fingerprint of the Cardano API key header."""
    import hashlib
    raw = (headers or {}).get("project_id", "") if isinstance(headers, dict) else ""
    return hashlib.sha256(str(raw).encode("utf-8")).hexdigest()[:12]


def record_iagon_auth_error(status_code: int, headers: Optional[Dict[str, str]] = None, cooldown_s: float = _IAGON_AUTH_COOLDOWN_S) -> bool:
    """Record an Iagon Insight HTTP 402/403 auth/credit error.

    Returns True the first time a cooldown window opens for this key (so callers
    log a single actionable warning instead of flooding logs per wallet).
    """
    now = _bf_monotonic()
    fp = _auth_key_fingerprint(headers)
    already_open = (
        _iagon_auth_failure["until"] is not None
        and now < _iagon_auth_failure["until"]
        and _iagon_auth_failure["key_hash"] == fp
    )
    _iagon_auth_failure["until"] = now + cooldown_s
    _iagon_auth_failure["key_hash"] = fp
    _iagon_auth_failure["status"] = status_code
    return not already_open


def is_iagon_auth_in_cooldown(headers: Optional[Dict[str, str]] = None) -> bool:
    """Return True if the same API key recently hit HTTP 402/403 within the cooldown window."""
    until = _iagon_auth_failure["until"]
    if until is None:
        return False
    if _bf_monotonic() >= until:
        return False
    return _iagon_auth_failure["key_hash"] == _auth_key_fingerprint(headers)


def clear_iagon_auth_cooldown() -> None:
    """Reset the auth cooldown state (called on HTTP 200 or in tests)."""
    _iagon_auth_failure["until"] = None
    _iagon_auth_failure["key_hash"] = None
    _iagon_auth_failure["status"] = None


def _parse_retry_after(response: httpx.Response, default_delay: float) -> float:
    """Parse Retry-After seconds header (clamped 1..60s) when present on HTTP 429."""
    headers = getattr(response, "headers", None)
    if not headers:
        return default_delay
    raw = headers.get("retry-after")
    if raw is None:
        return default_delay
    try:
        parsed = float(raw)
        return max(1.0, min(60.0, parsed))
    except (TypeError, ValueError):
        return default_delay


def record_iagon_headers(headers) -> None:
    """Capture live X-Credits-* and X-RateLimit-* headers returned by Iagon Insight."""
    if not headers:
        return
    try:
        charged = headers.get("x-credits-charged")
        if charged is not None:
            c = int(charged)
            _iagon_quota_state["last_credits_charged"] = c
            _blockfrost_stats["credits_charged"] += c
        rem = headers.get("x-credits-remaining")
        if rem is not None:
            _iagon_quota_state["credits_remaining"] = int(rem)
        rl_lim = headers.get("x-ratelimit-limit")
        if rl_lim is not None:
            _iagon_quota_state["ratelimit_limit"] = int(rl_lim)
        rl_rem = headers.get("x-ratelimit-remaining")
        if rl_rem is not None:
            _iagon_quota_state["ratelimit_remaining"] = int(rl_rem)
    except (TypeError, ValueError):
        pass


def iagon_quota_snapshot() -> Dict[str, Optional[int]]:
    """Return latest observed Iagon Insight credit and daily rate-limit counters."""
    return dict(_iagon_quota_state)


class _TokenBucket:
    def __init__(self, capacity: float, refill_per_s: float):
        self.capacity = capacity
        self.refill = refill_per_s
        self.tokens = capacity
        self.ts = None  # lazily initialized so injected clocks work
        self._lock = asyncio.Lock()

    def _refill_now(self):
        now = _bf_monotonic()
        if self.ts is None:
            self.ts = now
        self.tokens = min(self.capacity, self.tokens + (now - self.ts) * self.refill)
        self.ts = now

    async def acquire(self):
        # GCRA-style: the balance may go negative, forming a virtual queue —
        # each caller claims a distinct future slot and sleeps exactly once
        # (no retry loop, no thundering herd when hundreds of scans queue).
        async with self._lock:
            self._refill_now()
            self.tokens -= 1
            deficit = -self.tokens
        if deficit > 0:
            await _bf_sleep(deficit / self.refill)

    def penalize(self):
        """Empty the bucket: after a 429 every caller drops to refill pace."""
        self.tokens = min(self.tokens, 0.0)


_blockfrost_bucket = _TokenBucket(
    _BLOCKFROST_BUCKET_CAPACITY, _BLOCKFROST_BUCKET_REFILL
)


def blockfrost_stats() -> Dict[str, int]:
    """Snapshot of global Blockfrost request/429 counters (monotonic)."""
    return dict(_blockfrost_stats)


async def blockfrost_fetch(
    path: str,
    *,
    method: str = "GET",
    timeout: float = 30.0,
    **kwargs,
) -> httpx.Response:
    """
    Make a Blockfrost API request with automatic fallback from internal RYO
    to external Blockfrost.io.

    Every attempt takes a token from the global pacing bucket; the
    concurrency semaphore is held only for the request itself (never across
    retry sleeps), so a 429 storm slows everyone smoothly instead of
    stalling the queue.
    """
    backoff = _BLOCKFROST_429_BACKOFF
    for attempt in range(_BLOCKFROST_429_RETRIES + 1):
        await _blockfrost_bucket.acquire()
        async with _blockfrost_semaphore:
            _blockfrost_stats["requests"] += 1
            response = await _blockfrost_fetch_once(
                path, method=method, timeout=timeout, **kwargs
            )
            record_iagon_headers(getattr(response, 'headers', None))
        if response.status_code == 200:
            clear_iagon_auth_cooldown()
        if response.status_code != 429:
            return response
        _blockfrost_stats["throttled_429"] += 1
        _blockfrost_bucket.penalize()
        if attempt < _BLOCKFROST_429_RETRIES:
            sleep_for = _parse_retry_after(response, backoff)
            logger.debug(
                f"Blockfrost 429 for {path} — retrying in {sleep_for:.1f}s"
            )
            await _bf_sleep(sleep_for)
            backoff *= 2
    return response


async def _blockfrost_fetch_once(
    path: str,
    *,
    method: str = "GET",
    timeout: float = 30.0,
    **kwargs,
) -> httpx.Response:
    """
    Single Blockfrost request with RYO → external fallback.

    Tries BLOCKFROST_BASE_URL first. On connection error, timeout, or 5xx,
    retries the same request against BLOCKFROST_EXTERNAL_URL.

    Args:
        path: API path (e.g. "/addresses/{addr}"). Must start with "/".
        method: HTTP method (default GET).
        timeout: Request timeout in seconds.
        **kwargs: Additional keyword arguments passed to client.request()
            (headers, params, json, etc.).

    Returns:
        httpx.Response from whichever endpoint succeeded (or the last failure).
    """
    from config import BLOCKFROST_BASE_URL, BLOCKFROST_EXTERNAL_URL

    client = get_client("blockfrost", timeout=timeout)
    primary_url = f"{BLOCKFROST_BASE_URL}{path}"

    # Try primary (internal RYO)
    try:
        response = await client.request(method, primary_url, timeout=timeout, **kwargs)
        if response.status_code not in _FALLBACK_STATUSES:
            return response
        # 5xx from primary — fall through to external
        logger.warning(
            f"Blockfrost primary returned {response.status_code} for {path}, "
            f"falling back to external"
        )
    except (httpx.ConnectError, httpx.ReadTimeout, httpx.WriteTimeout,
            httpx.PoolTimeout, httpx.ConnectTimeout) as exc:
        logger.warning(
            f"Blockfrost primary {type(exc).__name__} for {path}, "
            f"falling back to external"
        )

    # If primary == external, no point retrying the same URL
    if BLOCKFROST_BASE_URL == BLOCKFROST_EXTERNAL_URL:
        # Re-raise or return the failed response
        # Try once more with retry logic
        return await client.request(method, primary_url, timeout=timeout, **kwargs)

    # Try external fallback
    external_url = f"{BLOCKFROST_EXTERNAL_URL}{path}"
    return await client.request(method, external_url, timeout=timeout, **kwargs)


async def close_all():
    """
    Close all persistent HTTP clients.

    Call this during application shutdown to release connections cleanly.
    Each client gets a 2-second timeout to prevent blocking shutdown.
    """
    client_names = list(_clients.keys())
    for name in client_names:
        try:
            await asyncio.wait_for(_clients[name].aclose(), timeout=2.0)
            logger.debug(f"Closed HTTP client '{name}'")
        except asyncio.TimeoutError:
            logger.warning(f"Timeout closing HTTP client '{name}', skipping")
        except Exception as e:
            logger.warning(f"Error closing HTTP client '{name}': {e}")
    _clients.clear()
    logger.info(f"Closed {len(client_names)} HTTP client(s)")


def _redact_url(url) -> str:
    """Return scheme://host/path only (no userinfo, query or fragment) for safe logging."""
    try:
        from urllib.parse import urlsplit
        parts = urlsplit(str(url))
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
        return f"{parts.scheme}://{host}{parts.path}" if parts.scheme else parts.path
    except Exception:
        return "<unparseable-url>"
