"""Cross-session proactive pacing + 429 wait-and-resume for every provider.

Generalizes the Nous-only ``nous_rate_guard`` pattern to all LLM providers
(zai/GLM, deepseek, kimi, custom endpoints, ...):

* ``record_rate_limit``  — called right after a 429; parses the TRUE reset
  time from ``x-ratelimit-reset`` / ``Retry-After`` headers (or the error
  context's ``reset_at``) and persists it UNCUT to the shared state file
  ``$HERMES_HOME/rate_limits/<provider>.json`` so ALL sessions (CLI,
  gateway, cron, auxiliary models) can see the cooldown before spending
  another request on the same hole. The wait cap applies to how long a
  caller naps per pass, never to the recorded truth — capping the record
  would guarantee a second 429 against an already-limited provider (the
  exact retry amplification ``nous_rate_guard`` exists to prevent).
* ``on_rate_limited``  — sleep out the cooldown in cap-sized interruptible
  passes; returns the seconds actually waited (``None`` on interrupt).
* ``pace_before_request`` — proactive pacing: if ``HERMES_RATE_RPM`` (or
  ``HERMES_RATE_RPM_<PROVIDER>``) is set, gate admission to keep the
  request rate under the cap, so the provider never has to send a 429.
  Pacing sleeps happen OUTSIDE the lock so other providers never block
  behind them (no cross-provider head-of-line blocking).
* ``credential_base_url_override`` — credential-endpoint enforcement: if
  every pool entry of a provider carries the same ``base_url``, every
  client for that provider must use it. A stale or foreign base_url (a
  relay the provider has no relationship with) makes each call fail with
  ``400 Invalid model name ... for your key`` — non-retryable.

Env knobs:
  HERMES_RATE_RPM_<PROVIDER>   e.g. HERMES_RATE_RPM_ZAI=10  (0/absent = off)
  HERMES_RATE_RPM              global fallback cap for all providers
  HERMES_429_DEFAULT_WAIT      wait when no reset header (default 20s)
  HERMES_429_MAX_WAIT          single sleep pass cap (default 900s)
  HERMES_429_TOTAL_MAX         total wait budget per retry loop (default
                               3600s; enforced by the caller hook)
  HERMES_429_WINDOW_MAX        skip waiting when the true reset exceeds this
                               (0/unset = always wait-and-resume)
  HERMES_429_WAIT=0            escape hatch: disables auto-wait entirely

Nothing here raises: the call path must never fail because of the guard.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional

logger = logging.getLogger(__name__)

_STATE_SUBDIR = "rate_limits"
_LOCK = threading.Lock()
_LAST_REQUEST: dict[str, float] = {}
_AUTH_BASE_CACHE: dict[str, tuple[float, Optional[str]]] = {}
_DEFAULT_WAIT = 20.0
_MAX_WAIT = 900.0
_SLEEP_SLICE = 2.0
# ── Borrowed upstream pieces (all MIT, NousResearch/hermes-agent) ──────────
# PR #147130: Zhipu/bigmodel writes quota-window resets as a Beijing-time
# (UTC+8) wall clock inside the error message — "[1310][...您的限额将在
# 2026-10-14 21:16:13 重置。]" — with no Retry-After header and no seconds
# field anywhere else.
_ZH_RESET_RE = re.compile(
    r"将在\s*(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})\s*重置"
)
# PR #159603: Z.AI Coding Plan / bigmodel 13xx error-code taxonomy. 1302
# ("Rate limit reached for requests" — the plan's short request-frequency
# window, sends no Retry-After) and 1305 ("temporarily overloaded") ride out
# with a longer wait; 1308/1310 (quota) and 1313 (fair-use) are NOT waitable
# — waiting does not refill a quota, so fail fast instead of holding the turn.
_ZAI_QUOTA_CODES = frozenset({"1308", "1310", "1313"})
_ZAI_WAIT_CODES = frozenset({"1302", "1305"})
_ZAI_WAIT_DEFAULT_S = 30.0
# The 13xx taxonomy is a Z.AI/bigmodel convention (PR #159603 gates it on
# Z.AI too): other providers whose error text happens to contain a matching
# "code" must NOT be classified by it.
_ZAI_TAXONOMY_PROVIDERS = frozenset(
    {"zai", "z_ai", "zhipu", "bigmodel", "glm", "zai-coding", "z_ai_coding"}
)
# Providers whose pools may legitimately span multiple endpoints, or that
# ship a dedicated guard: credential-endpoint enforcement never applies.
_ENFORCE_EXCLUDED = frozenset({"unknown", "custom", "nous"})
_STATS: dict[str, int] = {
    "paces": 0,
    "cooldown_waits": 0,
    "rate_limits_recorded": 0,
    "base_urls_enforced": 0,
    "wait_seconds": 0,
}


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
    # Serialised: two threads recording 429s concurrently share this tmp
    # path (per-pid), and interleaved writes would corrupt it.
    with _LOCK:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
        os.replace(tmp, path)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


def _rpm_cap(provider: str) -> float:
    """Requests-per-minute cap for this provider (0 = no proactive pacing).
    Invalid or negative values disable; > 3600 clamps to 3600 (normalization
    borrowed from PR #14029)."""
    per = _env_float(f"HERMES_RATE_RPM_{_provider_key(provider).upper()}", 0.0)
    if per <= 0:
        per = _env_float("HERMES_RATE_RPM", 0.0)
    if per <= 0:
        return 0.0
    return min(per, 3600.0)


def _zai_code_from_text(text: str) -> Optional[str]:
    """Extract a Z.AI/bigmodel 13xx error code from an error string.

    Handles the two shapes seen in the wild: JSON body ``"code": "1302"`` and
    bigmodel's bracketed ``[1310][数据缓存失败...]`` prefix.
    """
    if not text:
        return None
    low = text.lower()
    m = re.search(r'code["\s:=>]+0*"?(13\d{2})"?', low) or re.search(r"\[(13\d{2})\]", low)
    return m.group(1) if m else None


def _context_text(error_context: Optional[Mapping[str, Any]]) -> str:
    """Flatten an error_context mapping to one searchable string."""
    if not error_context:
        return ""
    try:
        return " ".join(
            str(v) for v in error_context.values() if isinstance(v, (str, int, float))
        )
    except Exception:
        return ""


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
    # Borrowed from PR #147130: Zhipu writes Beijing-time resets inside the
    # message text ("...将在 2026-10-14 21:16:13 重置") with no usable header.
    zh_text = _context_text(error_context)
    if zh_text:
        m = _ZH_RESET_RE.search(zh_text)
        if m:
            try:
                y, mo, d, h, mi, s = (int(g) for g in m.groups())
                dt = datetime(y, mo, d, h, mi, s, tzinfo=timezone(timedelta(hours=8)))
                return max(0.0, dt.timestamp() - time.time())
            except (ValueError, OverflowError):
                pass
    return None


def stats() -> dict[str, int]:
    """In-process counters (mirrors ``nous_rate_guard.stats``)."""
    with _LOCK:
        return dict(_STATS)


def is_throttle_enabled() -> bool:
    """Master switch for provider throttle (proactive pacing + 429 wait-and-resume).
    Disabled by default per user directive. Set HERMES_PROVIDER_THROTTLE_ENABLED=1 to enable."""
    return os.environ.get("HERMES_PROVIDER_THROTTLE_ENABLED", "0").strip().lower() in {
        "1", "true", "yes", "on"
    }


def record_rate_limit(
    provider: str,
    headers: Optional[Mapping[str, Any]] = None,
    error_context: Optional[Mapping[str, Any]] = None,
    default_wait: Optional[float] = None,
) -> float:
    """Record a 429 for this provider and return its TRUE reset wait.

    The shared state file persists the true reset uncut; the sleep cap
    applies to napping, never to the record. Never raises.
    """
    if not is_throttle_enabled():
        return 0.0
    wait = _parse_reset_seconds(headers, error_context)
    if wait is None:
        wait = default_wait if default_wait is not None else _env_float(
            "HERMES_429_DEFAULT_WAIT", _DEFAULT_WAIT
        )
    payload = {
        "provider": _provider_key(provider),
        "until": time.time() + wait,
        "recorded_at": time.time(),
        "wait": wait,
    }
    try:
        _atomic_write_json(_state_path(provider), payload)
        with _LOCK:
            _STATS["rate_limits_recorded"] += 1
    except Exception:
        logger.warning(
            "provider_throttle: could not persist rate limit state to %s",
            _state_path(provider),
            exc_info=True,
        )
    return wait


def cooldown_remaining(provider: str) -> float:
    """Seconds until the shared cooldown for this provider expires (0 = clear).

    State files whose cooldown expired more than a day ago are deleted on
    read (borrowed from PR #14029) so `rate_limits/` does not accumulate
    garbage forever.
    """
    if not is_throttle_enabled():
        return 0.0
    path = _state_path(provider)
    try:
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
        until = float(payload.get("until", 0))
        remaining = until - time.time()
        if remaining <= 0 and time.time() - until > 86400.0:
            try:
                os.unlink(path)
            except OSError:
                pass
        return max(0.0, remaining)
    except Exception:
        return 0.0


def format_remaining(seconds: float) -> str:
    """Human-readable duration (borrowed from PR #14029)."""
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        m, sec = divmod(s, 60)
        return f"{m}m {sec}s" if sec else f"{m}m"
    h, remainder = divmod(s, 3600)
    m = remainder // 60
    return f"{h}h {m}m" if m else f"{h}h"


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
    429 cooldown. Never raises; sleeps strictly OUTSIDE the lock (a pacing
    nap must not block other providers or credential reads), and the RPM
    gate is interruptible.
    """
    if not is_throttle_enabled():
        return
    key = _provider_key(provider)
    try:
        # Shared 429 cooldown first (cross-session). Loop until it is
        # actually clear: a single capped nap is not enough when the true
        # reset exceeds HERMES_429_MAX_WAIT — releasing the request early
        # would land a guaranteed second 429 (retry amplification).
        remaining = cooldown_remaining(key)
        while remaining > 0:
            wait = min(remaining, _env_float("HERMES_429_MAX_WAIT", _MAX_WAIT))
            logger.info(
                "provider_throttle: %s cooling down %.0fs (shared 429 state) — waiting",
                key, remaining,
            )
            with _LOCK:
                _STATS["cooldown_waits"] += 1
            _interruptible_sleep(wait, agent)
            if agent is not None and getattr(agent, "_interrupt_requested", False):
                return
            remaining = cooldown_remaining(key)
        # Proactive RPM pacing: admission gated on the per-provider
        # last-send stamp; re-check after every nap so concurrent senders
        # queue fairly instead of stampeding when the window reopens.
        rpm = _rpm_cap(key)
        if rpm > 0:
            min_interval = 60.0 / rpm
            while True:
                with _LOCK:
                    last = _LAST_REQUEST.get(key)
                    now = time.monotonic()
                    if last is None or now - last >= min_interval:
                        _LAST_REQUEST[key] = now
                        _STATS["paces"] += 1
                        return
                    wait_s = min_interval - (now - last)
                _interruptible_sleep(wait_s, agent)
                if agent is not None and getattr(agent, "_interrupt_requested", False):
                    return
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
    with _LOCK:
        _STATS["base_urls_enforced"] += 1
    return cred_base


def on_rate_limited(
    provider: str,
    agent: Any = None,
    headers: Optional[Mapping[str, Any]] = None,
    error_context: Optional[Mapping[str, Any]] = None,
    error_text: Optional[str] = None,
) -> Optional[float]:
    """Record a 429 and sleep out the wait (interruptible, cap-sized passes).

    Returns the seconds actually waited, or ``None`` when nothing should be
    waited (interrupted / disabled / quota-classified / reset beyond
    ``HERMES_429_WINDOW_MAX``) so the caller can fall through to the normal
    recovery path.
    """
    try:
        if not is_throttle_enabled():
            return None
        if os.environ.get("HERMES_429_WAIT", "1").strip().lower() in {"0", "false", "off"}:
            return None
        key = _provider_key(provider)
        # PR #159603 borrow: Z.AI/bigmodel 13xx taxonomy. Quota/fair-use
        # 429s are not waitable — waiting does not refill a quota.
        text = error_text or _context_text(error_context)
        zai_code = (
            _zai_code_from_text(text) if key in _ZAI_TAXONOMY_PROVIDERS else None
        )
        if zai_code in _ZAI_QUOTA_CODES:
            logger.info(
                "provider_throttle: %s quota 429 (code %s) — not waitable, failing fast",
                key, zai_code,
            )
            return None
        # PR #159603 borrow: code 1302/1305 carry no Retry-After; the plain
        # 20s default keeps landing inside the window, so wait 30s instead.
        default_wait = _ZAI_WAIT_DEFAULT_S if zai_code in _ZAI_WAIT_CODES else None
        true_wait = record_rate_limit(
            key, headers=headers, error_context=error_context,
            default_wait=default_wait,
        )
        # Idea from PR #147130: a usage-window reset longer than
        # HERMES_429_WINDOW_MAX cannot honestly be ridden out mid-turn
        # (0 / unset = keep the current wait-and-resume behaviour).
        window_max = _env_float("HERMES_429_WINDOW_MAX", 0.0)
        if window_max > 0 and true_wait > window_max:
            logger.info(
                "provider_throttle: %s reset %.0fs beyond HERMES_429_WINDOW_MAX %.0fs — not riding it out",
                key, true_wait, window_max,
            )
            return None
        sleep_cap = _env_float("HERMES_429_MAX_WAIT", _MAX_WAIT)
        # The budget must cover the TRUE reset, not an arbitrary 2 passes:
        # otherwise a long reset returns early, the caller retries into the
        # still-hot cooldown and burns extra 429 round trips. Bounded by
        # HERMES_429_TOTAL_MAX (the caller hook enforces the same knob).
        total_max = _env_float("HERMES_429_TOTAL_MAX", 3600.0)
        budget = min(total_max, max(2.0 * sleep_cap, true_wait + 60.0))
        logger.info(
            "provider_throttle: %s rate limited (code %s) — true reset %s, waiting (pass cap %.0fs)",
            key, zai_code or "-", format_remaining(true_wait), sleep_cap,
        )
        if agent is not None:
            try:
                agent._buffer_status(
                    f"⏳ Provider rate limited ({key}) — waiting "
                    f"{format_remaining(min(true_wait, sleep_cap))}, will retry automatically..."
                )
            except Exception:
                pass
        slept_total = 0.0
        while slept_total < budget:
            remaining = cooldown_remaining(key)
            if remaining <= 0:
                break
            slept = _interruptible_sleep(min(remaining, sleep_cap), agent)
            slept_total += slept
            with _LOCK:
                _STATS["wait_seconds"] += int(slept)
            if agent is not None and getattr(agent, "_interrupt_requested", False):
                return None
            if slept <= 0:
                break
        return slept_total if slept_total > 0 else None
    except Exception:
        logger.debug("provider_throttle: on_rate_limited error ignored", exc_info=True)
        return None
