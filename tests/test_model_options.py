"""Tests for provider model/effort specs, validation, and model discovery."""
from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from recharge_ai_task import model_options
from recharge_ai_task.config import AppConfig, PROVIDERS
from recharge_ai_task.model_options import (
    ModelChoice,
    discover_models,
    opencode_cli_model,
    opencode_model_ref,
    parse_opencode_model,
    provider_model_spec,
    validate_model_and_effort,
)


def test_provider_specs_cover_all_providers():
    assert set(model_options.PROVIDER_MODEL_SPECS) == set(PROVIDERS)
    codex = provider_model_spec("codex")
    assert codex.model_supported and codex.effort_supported
    assert not codex.effort_editable and not codex.effort_requires_model
    assert codex.allowed_efforts == ()
    assert codex.default_efforts == ("low", "medium", "high", "xhigh", "max", "ultra", "persistent")

    claude = provider_model_spec("claude")
    assert claude.allowed_efforts == ("low", "medium", "high", "xhigh", "max")
    assert tuple(choice.id for choice in claude.fallback_models) == ("opus", "sonnet", "haiku", "fable", "best")

    muse = provider_model_spec("muse")
    assert muse.allowed_efforts == ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
    assert "muse login" in muse.limitation_note and "META_API_KEY" in muse.limitation_note

    agy = provider_model_spec("antigravity")
    assert agy.allowed_efforts == ("none", "low", "medium", "high", "xhigh", "max")
    assert "agy models" in agy.limitation_note

    gemini = provider_model_spec("gemini")
    assert gemini.model_supported and not gemini.effort_supported
    assert gemini.allowed_efforts == () and gemini.default_efforts == ()
    assert tuple(choice.id for choice in gemini.fallback_models) == ("auto", "pro", "flash", "flash-lite")
    assert "modelConfigs.customAliases" in gemini.limitation_note

    opencode = provider_model_spec("opencode")
    assert opencode.effort_supported and opencode.effort_editable and opencode.effort_requires_model
    assert opencode.effort_label == "_Effort / variant"
    assert opencode.allowed_efforts == ()
    assert opencode.default_efforts == ("low", "medium", "high", "xhigh", "max")

    with pytest.raises(ValueError, match="supported provider"):
        provider_model_spec("unknown")


@pytest.mark.parametrize(
    ("provider", "model", "effort", "expected"),
    [
        ("codex", "  gpt-5.4  ", "  XHIGH ", ("gpt-5.4", "xhigh")),
        ("codex", "", "custom-tier", ("", "custom-tier")),
        ("claude", "opus", "HIGH", ("opus", "high")),
        ("muse", "muse-spark", "Minimal", ("muse-spark", "minimal")),
        ("antigravity", "gemini-helium-xhigh", "none", ("gemini-helium-xhigh", "none")),
        ("gemini", "flash-lite", "", ("flash-lite", "")),
        ("opencode", "", "", ("", "")),
        ("opencode", "openai/gpt-5", "high", ("openai/gpt-5", "high")),
        ("opencode", "openrouter/anthropic/claude-sonnet-4#Max", "", ("openrouter/anthropic/claude-sonnet-4", "Max")),
    ],
)
def test_validate_model_and_effort_accepts_valid_inputs(provider, model, effort, expected):
    assert validate_model_and_effort(provider, model, effort) == expected


@pytest.mark.parametrize(
    ("provider", "model", "effort", "match"),
    [
        ("claude", "sonnet", "ultra", "Unsupported claude effort"),
        ("muse", "m1", "persistent", "Unsupported muse effort"),
        ("antigravity", "a1", "minimal", "Unsupported antigravity effort"),
        ("gemini", "pro", "high", "modelConfigs.customAliases"),
        ("codex", "--model=bad", "", "start with '-'"),
        ("claude", "opus", "-high", "start with '-'"),
        ("muse", "bad\nmodel", "", "control characters"),
        ("codex", "bad model", "", "whitespace"),
        ("antigravity", "a\0b", "", "NUL"),
        ("codex", "", "low\thigh", "control characters"),
    ],
)
def test_validate_model_and_effort_rejects_invalid_inputs(provider, model, effort, match):
    with pytest.raises(ValueError, match=match):
        validate_model_and_effort(provider, model, effort)


def test_opencode_model_parsing_and_formatting():
    assert parse_opencode_model("", "") is None
    assert opencode_model_ref("", "") is None
    assert opencode_cli_model("", "") == ""

    assert parse_opencode_model("openai/gpt-5") == ("openai", "gpt-5", "")
    assert opencode_model_ref("openai/gpt-5") == {"providerID": "openai", "id": "gpt-5"}
    assert opencode_cli_model("openai/gpt-5") == "openai/gpt-5"

    assert parse_opencode_model("openai/gpt-5", "high") == ("openai", "gpt-5", "high")
    assert parse_opencode_model("openai/gpt-5#high") == ("openai", "gpt-5", "high")
    assert opencode_model_ref("openai/gpt-5", "high") == {
        "providerID": "openai",
        "id": "gpt-5",
        "variant": "high",
    }
    assert opencode_cli_model("openai/gpt-5", "high") == "openai/gpt-5#high"
    assert opencode_cli_model("openrouter/anthropic/claude#Max") == "openrouter/anthropic/claude#Max"

    with pytest.raises(ValueError, match="requires a provider/model"):
        parse_opencode_model("", "high")
    with pytest.raises(ValueError, match="cannot contain '#'"):
        parse_opencode_model("openai/gpt-5", "low#high")
    with pytest.raises(ValueError, match="not both"):
        parse_opencode_model("openai/gpt-5#low", "high")
    with pytest.raises(ValueError, match="provider/model format"):
        parse_opencode_model("gpt-5")
    with pytest.raises(ValueError, match="provider/model format"):
        parse_opencode_model("openai/")
    with pytest.raises(ValueError, match="provider/model format"):
        parse_opencode_model("/gpt-5")
    with pytest.raises(ValueError, match="non-empty token"):
        parse_opencode_model("openai/gpt-5#")
    with pytest.raises(ValueError, match="without '#'"):
        parse_opencode_model("openai/gpt-5#a#b")


def test_discover_models_static_providers_skip_subprocess(monkeypatch):
    def fail_run(*args, **kwargs):
        pytest.fail("Static provider discovery must not run a subprocess")

    monkeypatch.setattr(model_options.subprocess, "run", fail_run)
    claude = discover_models("claude", config=AppConfig())
    assert claude.source == "static"
    assert tuple(c.id for c in claude.models) == ("opus", "sonnet", "haiku", "fable", "best")

    gemini = discover_models("gemini", config=AppConfig())
    assert gemini.source == "static"
    assert tuple(c.id for c in gemini.models) == ("auto", "pro", "flash", "flash-lite")


def test_discover_codex_models_parses_sorts_default_and_handles_errors(tmp_path, monkeypatch):
    from recharge_ai_task import codex_creation

    seen = {}

    class FakeServer:
        def __init__(self, home, *, executable=None, timeout=15):
            seen["home"] = home
            seen["executable"] = executable
            seen["timeout"] = timeout

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def call(self, method, params):
            assert method == "model/list" and params == {}
            return {
                "data": [
                    {"id": "hidden-m", "displayName": "Hidden", "hidden": True},
                    {
                        "id": "m-first",
                        "displayName": "First Model",
                        "supportedReasoningEfforts": [{"reasoningEffort": "low"}, {"reasoningEffort": "high"}],
                        "defaultReasoningEffort": "low",
                    },
                    {
                        "model": "m-default",
                        "displayName": "Default Model",
                        "isDefault": True,
                        "supportedReasoningEfforts": [
                            {"reasoningEffort": "medium"},
                            {"reasoningEffort": "xhigh"},
                            {"reasoningEffort": "medium"},
                        ],
                        "defaultReasoningEffort": "medium",
                    },
                ]
            }

    monkeypatch.setattr(codex_creation, "CreationServer", FakeServer)
    catalog = discover_models("codex", config=AppConfig(codex_path="/bin/codex"), profile=str(tmp_path), timeout=4.5)
    assert seen == {"home": str(tmp_path.resolve()), "executable": "/bin/codex", "timeout": 4.5}
    assert catalog.source == "live"
    assert catalog.models == (
        ModelChoice("m-default", "Default Model (default)", ("medium", "xhigh"), "medium"),
        ModelChoice("m-first", "First Model", ("low", "high"), "low"),
    )

    def broken(*args, **kwargs):
        raise RuntimeError("Codex unavailable")

    monkeypatch.setattr(codex_creation, "CreationServer", broken)
    fallback = discover_models("codex", config=AppConfig(), profile=str(tmp_path))
    assert fallback.source == "unavailable"
    assert fallback.models == ()
    assert "Codex unavailable" in fallback.note


def test_discover_antigravity_models_filters_status_lines_and_handles_failure(tmp_path, monkeypatch):
    from recharge_ai_task import antigravity

    monkeypatch.setattr(antigravity, "discover_antigravity", lambda path: "/bin/agy")
    monkeypatch.setattr(antigravity, "antigravity_cli_home", lambda: tmp_path / "agy-home")
    captured = {}

    def fake_run(args, **kwargs):
        captured["args"] = args
        captured["env"] = kwargs["env"]
        return SimpleNamespace(
            returncode=0,
            stdout=(
                "Fetching available models...\n"
                "gemini-helium-xhigh\tGemini Helium (XHigh)\n"
                "gemini-helium-xhigh\tDuplicate\n"
                "--bad\tBad Flag\n"
                "claude-sonnet\tClaude Sonnet\n"
            ),
            stderr="",
        )

    monkeypatch.setattr(model_options.subprocess, "run", fake_run)
    catalog = discover_models("antigravity", config=AppConfig(antigravity_path="/bin/agy"))
    assert captured["args"] == ["/bin/agy", "models"]
    assert captured["env"]["ANTIGRAVITY_CLI_HOME"] == str((tmp_path / "agy-home").resolve())
    assert catalog.source == "live"
    assert catalog.models == (
        ModelChoice("gemini-helium-xhigh", "Gemini Helium (XHigh)"),
        ModelChoice("claude-sonnet", "Claude Sonnet"),
    )

    monkeypatch.setattr(
        model_options.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(subprocess.TimeoutExpired(["/bin/agy", "models"], 8.0)),
    )
    failed = discover_models("antigravity", config=AppConfig())
    assert failed.source == "unavailable"
    assert failed.models == ()
    assert failed.note


def test_discover_opencode_models_parses_provider_slash_lines(monkeypatch):
    from recharge_ai_task import opencode

    monkeypatch.setattr(opencode, "discover_opencode", lambda path: "/bin/opencode")
    monkeypatch.setattr(
        model_options.subprocess,
        "run",
        lambda args, **kwargs: SimpleNamespace(
            returncode=0,
            stdout="Loading models...\nopenai/gpt-5\nnot-a-model\nopenai/gpt-5\nanthropic/claude-sonnet-4\n",
            stderr="",
        ),
    )
    catalog = discover_models("opencode", config=AppConfig(opencode_path="/bin/opencode"))
    assert catalog.source == "live"
    assert catalog.models == (
        ModelChoice("openai/gpt-5", "openai/gpt-5"),
        ModelChoice("anthropic/claude-sonnet-4", "anthropic/claude-sonnet-4"),
    )

    monkeypatch.setattr(
        model_options.subprocess,
        "run",
        lambda args, **kwargs: SimpleNamespace(returncode=1, stdout="", stderr="command failed"),
    )
    failed = discover_models("opencode", config=AppConfig())
    assert failed.source == "unavailable"
    assert "command failed" in failed.note


def test_discover_muse_models_success_and_auth_failure(monkeypatch):
    from recharge_ai_task import muse

    monkeypatch.setattr(muse, "discover_muse", lambda path: "/bin/muse")
    captured = {}

    def ok_run(args, **kwargs):
        captured["args"] = args
        captured["env"] = kwargs["env"]
        return SimpleNamespace(returncode=0, stdout="Available models:\nmuse-alpha\nmuse-beta\nmuse-alpha\n", stderr="")

    monkeypatch.setattr(model_options.subprocess, "run", ok_run)
    catalog = discover_models("muse", config=AppConfig(muse_path="/bin/muse"))
    assert captured["args"] == ["/bin/muse", "exec", "--list-models"]
    assert captured["env"]["MUSE_NO_AUTO_UPDATE"] == "1"
    assert catalog.source == "live"
    assert catalog.models == (ModelChoice("muse-alpha", "muse-alpha"), ModelChoice("muse-beta", "muse-beta"))

    monkeypatch.setattr(
        model_options.subprocess,
        "run",
        lambda args, **kwargs: SimpleNamespace(returncode=1, stdout="", stderr="Please run muse login (secret-token)"),
    )
    failed = discover_models("muse", config=AppConfig())
    assert failed.source == "unavailable"
    assert failed.models == ()
    assert "muse login" in failed.note and "META_API_KEY" in failed.note
    assert "secret-token" not in failed.note
