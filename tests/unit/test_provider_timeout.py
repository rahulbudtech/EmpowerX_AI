"""Task 18 — provider HTTP timeout is wired from settings."""

from __future__ import annotations

import inspect

from app.core.config import Settings
from app.modules.radiology.providers import anthropic as anthropic_provider
from app.modules.radiology.providers import gemini as gemini_provider
from app.modules.radiology.providers import call_provider


def test_settings_default_llm_http_timeout_is_120() -> None:
    cfg = Settings(_env_file=None, app_env="local", enable_openapi=False)
    assert cfg.llm_http_timeout_seconds == 120.0


def test_call_provider_accepts_timeout_kwarg() -> None:
    sig = inspect.signature(call_provider)
    assert "timeout_seconds" in sig.parameters


def test_gemini_and_anthropic_call_findings_accept_timeout() -> None:
    assert "timeout_seconds" in inspect.signature(gemini_provider.call_findings).parameters
    assert "timeout_seconds" in inspect.signature(anthropic_provider.call_findings).parameters
