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
    monkeypatch.setenv("HERMES_PROVIDER_THROTTLE_ENABLED", "1")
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


# ── borrowed upstream behaviour (PRs #147130 / #159603 / #14029, MIT) ──────

def test_zh_reset_message_parsed(home):
    """PR #147130 borrow: Zhipu Beijing-time wall clock inside the message."""
    pt.record_rate_limit("zai", error_context={
        "message": "[1310][数据缓存失败，您的限额将在 2099-01-01 00:00:00 重置。]"
    })
    payload = json.loads((home / "rate_limits" / "zai.json").read_text(encoding="utf-8"))
    assert payload["wait"] > 10000  # 2099 is far away — parsed, not defaulted


def test_zai_quota_code_fails_fast(home):
    """PR #159603 borrow: 1308/1310/1313 quota 429s are not waitable."""
    class Agent:
        _interrupt_requested = False
    assert pt.on_rate_limited("zai", agent=Agent(),
                              error_text='429 {"error": {"code": "1308"}}') is None
    assert not (home / "rate_limits" / "zai.json").exists()  # nothing recorded


def test_zai_1302_waits_longer(home, monkeypatch):
    """PR #159603 borrow: code 1302 sends no Retry-After — default 30s, not 20s."""
    calls = {"n": 0}

    def fake_remaining(provider):
        calls["n"] += 1
        return 30.0 if calls["n"] == 1 else 0.0

    monkeypatch.setattr(pt, "cooldown_remaining", fake_remaining)
    monkeypatch.setattr(pt, "_interruptible_sleep", lambda seconds, agent=None: seconds)
    slept = pt.on_rate_limited("zai", error_text='"code": "1302"')
    assert slept is not None and 28 <= slept <= 32


def test_window_max_skips_long_resets(home, monkeypatch):
    """PR #147130 idea: resets beyond HERMES_429_WINDOW_MAX are not ridden out."""
    monkeypatch.setenv("HERMES_429_WINDOW_MAX", "60")
    assert pt.on_rate_limited("zai", headers={"retry-after": "4000"}) is None


def test_format_remaining():
    assert pt.format_remaining(30) == "30s"
    assert pt.format_remaining(60) == "1m"
    assert pt.format_remaining(90) == "1m 30s"
    assert pt.format_remaining(3600) == "1h"


def test_stale_state_file_cleaned_up(home):
    """PR #14029 borrow: expired-by-a-day state files are deleted on read."""
    path = home / "rate_limits" / "zai.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"until": time.time() - 2 * 86400}), encoding="utf-8")
    assert pt.cooldown_remaining("zai") == 0.0
    assert not path.exists()


def test_zai_code_extraction():
    assert pt._zai_code_from_text('HTTP 400: {"error": {"code": "1302"}}') == "1302"
    assert pt._zai_code_from_text("[1310][数据缓存失败]") == "1310"
    assert pt._zai_code_from_text("1300 tokens used") is None  # bare number, no marker


def test_taxonomy_gated_to_zai_providers(home, monkeypatch):
    """Review R1: a non-Z.AI provider whose error text happens to contain a
    matching "code" must not be classified by the 13xx taxonomy."""
    monkeypatch.setenv("HERMES_429_DEFAULT_WAIT", "0.5")
    monkeypatch.setattr(pt, "_interruptible_sleep", lambda seconds, agent=None: seconds)
    calls = {"n": 0}

    def fake_remaining(provider):
        calls["n"] += 1
        return 0.5 if calls["n"] == 1 else 0.0

    monkeypatch.setattr(pt, "cooldown_remaining", fake_remaining)
    # deepseek + "1308" in text → NOT quota fail-fast; waits normally.
    slept = pt.on_rate_limited("deepseek", error_text='"code": "1310"')
    assert slept is not None and 0.3 <= slept <= 0.7


def test_pace_loops_until_cooldown_clear(home, monkeypatch):
    """Review R-A: a shared cooldown longer than HERMES_429_MAX_WAIT must
    not release the request after one capped nap (retry amplification)."""
    monkeypatch.setattr(pt, "_interruptible_sleep", lambda seconds, agent=None: seconds)
    monkeypatch.setattr(pt, "_rpm_cap", lambda provider: 0.0)
    seq = [1800.0, 900.0, 0.0]  # true reset > 2 passes → loop until clear
    monkeypatch.setattr(pt, "cooldown_remaining", lambda provider: seq.pop(0))
    before = pt.stats()["cooldown_waits"]
    pt.pace_before_request("zai")
    assert pt.stats()["cooldown_waits"] - before == 2  # slept twice, released only when clear


def test_on_rate_limited_budget_covers_true_reset(home, monkeypatch):
    """Review R-B: the wait budget derives from the TRUE reset (capped by
    HERMES_429_TOTAL_MAX), not 2×sleep_cap — a 3000s reset rides out fully."""
    monkeypatch.setenv("HERMES_429_DEFAULT_WAIT", "3000")
    monkeypatch.setattr(pt, "_interruptible_sleep", lambda seconds, agent=None: seconds)
    seq = [3000.0, 2100.0, 1200.0, 300.0, 0.0]  # 900s passes burn it down
    monkeypatch.setattr(pt, "cooldown_remaining", lambda provider: seq.pop(0))
    slept = pt.on_rate_limited("zai")
    assert slept is not None and 2900 <= slept <= 3100  # old budget returned ~900


def test_throttle_disabled_by_default(home, monkeypatch):
    """When HERMES_PROVIDER_THROTTLE_ENABLED is not set, throttle features are no-ops."""
    monkeypatch.delenv("HERMES_PROVIDER_THROTTLE_ENABLED", raising=False)
    assert pt.is_throttle_enabled() is False
    assert pt.record_rate_limit("zai") == 0.0
    assert pt.cooldown_remaining("zai") == 0.0
    assert pt.on_rate_limited("zai") is None
    before_paces = pt.stats()["paces"]
    pt.pace_before_request("zai")
    assert pt.stats()["paces"] == before_paces

