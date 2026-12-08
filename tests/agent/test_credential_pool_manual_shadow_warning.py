"""A manual pool row must never shadow an env-seeded row silently.

Regression for the 2026-12 zai incident: ``auth.json`` held a revoked key under
``source: "manual"`` at priority 0 (imported from an external tool months earlier)
while the user's fresh ``GLM_API_KEY`` was seeded at priority 1.  Rotation tried the
manual row first, every request 401'd, and edits to ``.env`` changed nothing — for
days.  The fix is one ``hermes auth remove``; the point of these tests is that the
log now says so.
"""

import logging

import pytest

from agent.credential_pool import (
    PooledCredential,
    _warn_manual_shadow_once,
)


def _row(provider, source, priority, *, token="k", label=None, entry_id=None, **health):
    return PooledCredential(
        provider=provider,
        id=entry_id or f"{source.split(':')[-1]}-{priority}",
        label=label or source,
        auth_type="api_key",
        priority=priority,
        source=source,
        access_token=token,
        **health,
    )


class TestManualShadowWarning:
    def test_revoked_manual_row_over_env_row_warns_with_repair_command(self, monkeypatch, caplog):
        from agent import credential_pool as cp

        monkeypatch.setattr(cp, "_MANUAL_SHADOW_WARNED", set())
        entries = [
            _row("zai", "manual", 0, token="revoked-old-key", label="GLM Coding Plan (omp)",
                 entry_id="ed0bda", last_status=cp.STATUS_EXHAUSTED, last_error_code=401,
                 last_error_reason="1000"),
            _row("zai", "env:GLM_API_KEY", 1, token="fresh-key", entry_id="be2697"),
        ]
        with caplog.at_level(logging.WARNING, logger=cp.logger.name):
            _warn_manual_shadow_once("zai", entries)

        warnings = [r.getMessage() for r in caplog.records if "credential_pool.zai" in r.getMessage()]
        assert len(warnings) == 1, warnings
        msg = warnings[0]
        assert "manual" in msg and "env:GLM_API_KEY" in msg
        assert "HTTP 401" in msg, "must surface the dead row's last error so the operator can connect it to the 401s"
        assert "hermes auth remove zai ed0bda" in msg, "must name the exact repair command"

    def test_warns_once_per_process_per_provider(self, monkeypatch, caplog):
        from agent import credential_pool as cp

        monkeypatch.setattr(cp, "_MANUAL_SHADOW_WARNED", set())
        entries = [
            _row("zai", "manual", 0, token="a"),
            _row("zai", "env:GLM_API_KEY", 1, token="b"),
        ]
        with caplog.at_level(logging.WARNING, logger=cp.logger.name):
            _warn_manual_shadow_once("zai", entries)
            _warn_manual_shadow_once("zai", entries)
            _warn_manual_shadow_once("anthropic", [
                _row("anthropic", "manual", 0, token="a"),
                _row("anthropic", "env:ANTHROPIC_API_KEY", 1, token="b"),
            ])
        zai = [r for r in caplog.records if "credential_pool.zai" in r.getMessage()]
        anthropic = [r for r in caplog.records if "credential_pool.anthropic" in r.getMessage()]
        assert len(zai) == 1
        assert len(anthropic) == 1, "per-provider gate, not a global one"

    def test_same_key_both_sources_still_warns(self, monkeypatch, caplog):
        """Two sources for one provider fork on the next .env edit — warn before they diverge."""
        from agent import credential_pool as cp

        monkeypatch.setattr(cp, "_MANUAL_SHADOW_WARNED", set())
        entries = [
            _row("zai", "manual", 0, token="same"),
            _row("zai", "env:GLM_API_KEY", 1, token="same"),
        ]
        with caplog.at_level(logging.WARNING, logger=cp.logger.name):
            _warn_manual_shadow_once("zai", entries)
        assert [r for r in caplog.records if "credential_pool.zai" in r.getMessage()]

    def test_env_row_outranking_manual_is_silent(self, monkeypatch, caplog):
        """Operator deliberately promoted .env via ``hermes auth priority`` — nothing to say."""
        from agent import credential_pool as cp

        monkeypatch.setattr(cp, "_MANUAL_SHADOW_WARNED", set())
        entries = [
            _row("zai", "manual", 1, token="old"),
            _row("zai", "env:GLM_API_KEY", 0, token="new"),
        ]
        with caplog.at_level(logging.WARNING, logger=cp.logger.name):
            _warn_manual_shadow_once("zai", entries)
        assert not [r for r in caplog.records if "credential_pool.zai" in r.getMessage()]

    @pytest.mark.parametrize(
        "entries",
        [
            [_row("zai", "manual", 0, token="only-manual")],
            [_row("zai", "env:GLM_API_KEY", 1, token="only-env")],
            [_row("zai", "env:GLM_API_KEY", 0, token="a"), _row("zai", "env:ZAI_API_KEY", 1, token="b")],
            [],
        ],
    )
    def test_no_warning_without_both_kinds(self, monkeypatch, caplog, entries):
        from agent import credential_pool as cp

        monkeypatch.setattr(cp, "_MANUAL_SHADOW_WARNED", set())
        with caplog.at_level(logging.WARNING, logger=cp.logger.name):
            _warn_manual_shadow_once("zai", entries)
        assert not [r for r in caplog.records if "credential_pool.zai" in r.getMessage()]

    def test_load_pool_fires_warning_for_real_incident_shape(self, tmp_path, monkeypatch, caplog):
        """End-to-end: the incident's auth.json shape must produce the warning through load_pool."""
        import json

        from agent import credential_pool as cp

        home = tmp_path / "home"
        home.mkdir()
        (home / ".env").write_text("GLM_API_KEY=fresh-key\n", encoding="utf-8")
        (home / "auth.json").write_text(json.dumps({
            "version": 3,
            "providers": {},
            "credential_pool": {
                "zai": [{
                    "id": "ed0bda", "label": "GLM Coding Plan (omp zhipu-coding-plan)",
                    "auth_type": "api_key", "priority": 0, "source": "manual",
                    "access_token": "revoked-old-key", "last_status": "exhausted",
                    "last_error_code": 401, "last_error_reason": "1000",
                    "base_url": "https://open.bigmodel.cn/api/coding/paas/v4",
                }],
            },
        }), encoding="utf-8")
        monkeypatch.setattr(cp, "_MANUAL_SHADOW_WARNED", set())
        monkeypatch.setenv("HERMES_HOME", str(home))
        # No live endpoint probe in a unit test: an empty resolver table pins base_url to
        # ``env_url or inference_base_url`` without touching the network.
        monkeypatch.setattr(cp, "_ENV_BASE_URL_RESOLVERS", {})

        with caplog.at_level(logging.WARNING, logger=cp.logger.name):
            pool = cp.load_pool("zai")

        sources = sorted(e.source for e in pool._entries)
        assert sources == ["env:GLM_API_KEY", "manual"], sources
        msg = [r.getMessage() for r in caplog.records if "credential_pool.zai" in r.getMessage()]
        assert msg and "hermes auth remove zai ed0bda" in msg[0], msg
