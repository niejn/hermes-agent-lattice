"""Tests for agent.provider_throttle (proactive pacing + 429 wait-and-resume
+ credential-endpoint enforcement). Hermetic: HERMES home is patched to a
tmp_path, so no real auth.json / rate_limits state is touched."""

from __future__ import annotations

import json
import time

import pytest

from agent import provider_throttle as pt


@pytest.fixture()
def home(tmp_path, monkeypatch):
    """Point the module at a hermetic HERMES home and reset its caches."""
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(pt, "_AUTH_BASE_CACHE", {})
    monkeypatch.setattr(pt, "_LAST_REQUEST", {})
    monkeypatch.setattr(pt, "_STATS", dict(pt._STATS))
    return home


def _write_auth(home, pool: dict) -> None:
    (home / "auth.json").write_text(json.dumps({"credential_pool": pool}), encoding="utf-8")


def test_record_and_cooldown(home, monkeypatch):
    monkeypatch.setenv("HERMES_429_DEFAULT_WAIT", "0.5")
    wait = pt.record_rate_limit("zai")
    assert wait == pytest.approx(0.5, abs=0.1)
    rem = pt.cooldown_remaining("zai")
    assert 0 < rem <= 0.6
    assert (home / "rate_limits" / "zai.json").exists()
    # true reset persists UNUNCUT: a 4000s reset must not be capped in the record
    pt.record_rate_limit("zai", headers={"retry-after": "4000"})
    payload = json.loads((home / "rate_limits" / "zai.json").read_text(encoding="utf-8"))
    assert payload["wait"] == pytest.approx(4000.0)


def test_credential_override_enforces_and_excludes(home):
    _write_auth(home, {
        "zai": [{"base_url": "https://open.bigmodel.cn/api/coding/paas/v4"}],
        "custom": [{"base_url": "https://relay.example/v1"}],
        "nous": [{"base_url": "https://nous.example/v1"}],
        "multi": [{"base_url": "https://a.example/v1"}, {"base_url": "https://b.example/v1"}],
    })
    cred = "https://open.bigmodel.cn/api/coding/paas/v4"
    # foreign base_url gets enforced to the credential endpoint
    assert pt.credential_base_url_override("zai", "https://ai.example:8443/v1") == cred
    # matching base_url is a no-op
    assert pt.credential_base_url_override("zai", cred) is None
    # excluded providers are never enforced
    assert pt.credential_base_url_override("custom", "https://x/v1") is None
    assert pt.credential_base_url_override("nous", "https://x/v1") is None
    # multi-endpoint pool cannot be pinned to one endpoint
    assert pt.credential_base_url_override("multi", "https://x/v1") is None


def test_no_pool_no_enforcement(home):
    assert pt.credential_base_url_override("zai", "https://relay/v1") is None


def test_on_rate_limited_waits_and_records(home, monkeypatch):
    monkeypatch.setenv("HERMES_429_DEFAULT_WAIT", "0.5")
    slept = pt.on_rate_limited("zai")
    assert slept is not None and slept >= 0.4
    assert pt.stats()["rate_limits_recorded"] >= 1


def test_on_rate_limited_interrupt(home, monkeypatch):
    monkeypatch.setenv("HERMES_429_DEFAULT_WAIT", "5")
    class Agent:
        _interrupt_requested = True
    assert pt.on_rate_limited("zai", agent=Agent()) is None


def test_pace_first_admission_is_free(home, monkeypatch):
    monkeypatch.setenv("HERMES_RATE_RPM_ZAI", "600")
    t0 = time.monotonic()
    pt.pace_before_request("zai")
    assert time.monotonic() - t0 < 0.2
    assert pt.stats()["paces"] >= 1


def test_stats_shape(home):
    assert {"paces", "cooldown_waits", "rate_limits_recorded",
            "base_urls_enforced"} <= set(pt.stats().keys())
