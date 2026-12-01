"""Cross-session proactive pacing + 429 wait-and-resume for every provider.

Generalizes the Nous-only ``nous_rate_guard`` pattern to all LLM providers
(zai/GLM, deepseek, kimi, custom endpoints, ...):

* ``record_rate_limit``  — called right after a 429; parses the reset time
  from ``x-ratelimit-reset`` / ``Retry-After`` headers (or the error
  context's ``reset_at``) and writes it to a shared state file
  ``$HERMES_HOME/rate_limits/<provider>.json`` so ALL sessions (CLI,
  gateway, cron, auxiliary models) can see the cooldown before spending
  another request on the same hole.
* ``wait_out_cooldown``  — sleep until the shared cooldown expires (in
  small interruptible slices), bounded by ``HERMES_429_MAX_WAIT``.
* ``pace_before_request`` — proactive pacing: if ``HERMES_RATE_RPM`` (or
  ``HERMES_RATE_RPM_<PROVIDER>``) is set, sleep just enough to keep the
  request rate under the cap, so the provider never has to send a 429.

Env knobs:
  HERMES_RATE_RPM_<PROVIDER>   e.g. HERMES_RATE_RPM_ZAI=10  (0/absent = off)
  HERMES_RATE_RPM              global fallback cap for all providers
  HERMES_429_DEFAULT_WAIT      wait when no reset header (default 20s)
  HERMES_429_MAX_WAIT          single-wait cap (default 900s)

Nothing here raises: the call path must never fail because of the guard.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any, Mapping, Optional

logger = logging.getLogger(__name__)

_STATE_SUBDIR = "rate_limits"
_LOCK = threading.Lock()
_LAST_REQUEST: dict[str, float] = {}
_AUTH_BASE_CACHE: dict[str, tuple[float, Optional[str]]] = {}
_DEFAULT_WAIT = 20.0
_MAX_WAIT = 900.0
_SLEEP_SLICE = 2.0


def _provider_key(provider: str) -> str:
    return (provider or "unknown").strip().lower().replace("/", "_") or "unknown"


def _state_path(provider: str) -> str:
    try:
        from hermes_constants import get_hermes_home

        base = get_hermes_home()
    except Exception:
        base = None
    if not base:
        base = os.environ.get("HERMES_HOME") or os.path.join(
            os.path.expanduser("~"), ".hermes"
        )
    return os.path.join(base, _STATE_SUBDIR, f"{_provider_key(provider)}.json")


def _atomic_write_json(path: str, payload: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
    os.replace(tmp, path)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


def _rpm_cap(provider: str) -> float:
    """Requests-per-minute cap for this provider (0 = no proactive pacing)."""
    per = _env_float(f"HERMES_RATE_RPM_{_provider_key(provider).upper()}", 0.0)
    if per > 0:
        return per
    return _env_float("HERMES_RATE_RPM", 0.0)


def _parse_reset_seconds(
    headers: Optional[Mapping[str, Any]],
    error_context: Optional[Mapping[str, Any]],
) -> Optional[float]:
    """Best-effort reset-time estimate, seconds from now."""
    if error_context:
        reset_at = error_context.get("reset_at")
        if reset_at:
            try:
                return max(0.0, float(reset_at) - time.time())
            except (TypeError, ValueError):
                pass
    if headers:
        lowered = {}
        try:
            lowered = {str(k).lower(): v for k, v in dict(headers).items()}
        except Exception:
            lowered = {}
        for key in (
            "x-ratelimit-reset-requests-1h",
            "x-ratelimit-reset-requests",
            "x-ratelimit-reset",
            "retry-after",
        ):
            raw = lowered.get(key)
            if raw is None:
                continue
            try:
                val = float(raw)
                # Epoch-style absolute timestamps (ms or s) vs deltas.
                if val > 1e12:
                    return max(0.0, val / 1000.0 - time.time())
                if val > 1e9:
                    return max(0.0, val - time.time())
                return max(0.0, val)
            except (TypeError, ValueError):
                continue
    return None


def record_rate_limit(
    provider: str,
    headers: Optional[Mapping[str, Any]] = None,
    error_context: Optional[Mapping[str, Any]] = None,
) -> float:
    """Record a 429 for this provider and return the wait applied (seconds).

    Writes the shared state file; never raises.
    """
    wait = _parse_reset_seconds(headers, error_context)
    if wait is None:
        wait = _env_float("HERMES_429_DEFAULT_WAIT", _DEFAULT_WAIT)
    wait = min(wait, _env_float("HERMES_429_MAX_WAIT", _MAX_WAIT))
    payload = {
        "provider": _provider_key(provider),
        "until": time.time() + wait,
        "recorded_at": time.time(),
        "wait": wait,
    }
    try:
        _atomic_write_json(_state_path(provider), payload)
    except Exception:
        logger.warning(
            "provider_throttle: could not persist rate limit state to %s",
            _state_path(provider),
            exc_info=True,
        )
    return wait


def cooldown_remaining(provider: str) -> float:
    """Seconds until the shared cooldown for this provider expires (0 = clear)."""
    try:
        with open(_state_path(provider), encoding="utf-8") as fh:
            payload = json.load(fh)
        remaining = float(payload.get("until", 0)) - time.time()
        return max(0.0, remaining)
    except Exception:
        return 0.0


def _interruptible_sleep(seconds: float, agent: Any = None) -> float:
    """Sleep in slices; return the seconds actually slept. Stops early when
    the user interrupts the turn."""
    slept = 0.0
    while slept < seconds:
        if agent is not None and getattr(agent, "_interrupt_requested", False):
            break
        slice_ = min(_SLEEP_SLICE, seconds - slept)
        time.sleep(slice_)
        slept += slice_
    return slept


def pace_before_request(provider: str, agent: Any = None) -> None:
    """Called before every model request: proactive RPM pacing + shared
    429 cooldown. Never raises; sleeps at most ``HERMES_429_MAX_WAIT``.
    """
    try:
        key = _provider_key(provider)
        # Shared 429 cooldown first (cross-session).
        remaining = cooldown_remaining(key)
        if remaining > 0:
            wait = min(remaining, _env_float("HERMES_429_MAX_WAIT", _MAX_WAIT))
            logger.info(
                "provider_throttle: %s cooling down %.0fs (shared 429 state) — waiting",
                key, remaining,
            )
            _interruptible_sleep(wait, agent)
        # Proactive RPM pacing.
        rpm = _rpm_cap(key)
        if rpm > 0:
            min_interval = 60.0 / rpm
            with _LOCK:
                last = _LAST_REQUEST.get(key)
                now = time.monotonic()
                if last is not None:
                    delta = now - last
                    if delta < min_interval:
                        time.sleep(min_interval - delta)
                _LAST_REQUEST[key] = time.monotonic()
    except Exception:
        logger.debug("provider_throttle: pace error ignored", exc_info=True)


def credential_base_url_override(provider: str, current_base_url: Any) -> Optional[str]:
    """Credential-endpoint enforcement.

    If every credential-pool entry of this provider carries the SAME
    non-empty ``base_url``, requests for this provider must use it: a stale
    or foreign base_url (e.g. a relay the provider has no relationship
    with) makes every call fail with ``400 Invalid model name ... for your
    key`` — non-retryable, surfacing as "model isn't available".

    Returns the enforced base_url, or ``None`` when nothing should change
    (no pool, per-entry endpoints differ, or the url already matches).
    Providers excluded: ``custom`` (pools may legitimately be
    multi-endpoint) and ``nous`` (dedicated guard).
    """
    key = _provider_key(provider)
    if key in ("unknown", "custom", "nous"):
        return None
    now = time.time()
    with _LOCK:
        cached = _AUTH_BASE_CACHE.get(key)
        if cached and now - cached[0] < 5.0:
            cred_base = cached[1]
        else:
            cred_base = None
            try:
                from hermes_constants import get_hermes_home

                base = get_hermes_home()
            except Exception:
                base = None
            if not base:
                base = os.environ.get("HERMES_HOME") or os.path.join(
                    os.path.expanduser("~"), ".hermes"
                )
            try:
                with open(os.path.join(base, "auth.json"), encoding="utf-8") as fh:
                    entries = (json.load(fh).get("credential_pool", {}) or {}).get(key, []) or []
                bases = {
                    str(e.get("base_url") or "").strip()
                    for e in entries
                    if isinstance(e, dict)
                }
                bases.discard("")
                if len(bases) == 1:
                    cred_base = bases.pop()
            except Exception:
                cred_base = None
            _AUTH_BASE_CACHE[key] = (now, cred_base)
    if not cred_base:
        return None
    if str(current_base_url or "").strip() == cred_base:
        return None
    return cred_base


def on_rate_limited(
    provider: str,
    agent: Any = None,
    headers: Optional[Mapping[str, Any]] = None,
    error_context: Optional[Mapping[str, Any]] = None,
) -> Optional[float]:
    """Record a 429 and sleep out the wait (interruptible).

    Returns the seconds actually waited, or ``None`` when nothing was
    waited (interrupted / disabled) so the caller can fall through to the
    normal recovery path.
    """
    try:
        if os.environ.get("HERMES_429_WAIT", "1").strip().lower() in {"0", "false", "off"}:
            return None
        key = _provider_key(provider)
        wait = record_rate_limit(key, headers=headers, error_context=error_context)
        logger.info(
            "provider_throttle: %s rate limited — waiting %.0fs before retry",
            key, wait,
        )
        if agent is not None:
            try:
                agent._buffer_status(
                    f"⏳ Provider rate limited ({key}) — waiting {wait:.0f}s, "
                    "will retry automatically..."
                )
            except Exception:
                pass
        slept = _interruptible_sleep(wait, agent)
        if agent is not None and getattr(agent, "_interrupt_requested", False):
            return None
        return slept
    except Exception:
        logger.debug("provider_throttle: on_rate_limited error ignored", exc_info=True)
        return None
