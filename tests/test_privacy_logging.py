"""Tests for log privacy levels, credential redaction, rotation, and diagnostic export (Review item 6.5)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import stat

import pytest

from recharge_ai_task import activity, cli, config, tray
from recharge_ai_task.activity import (
    ActivityLog,
    FULL_MESSAGE_MAX_CHARS,
    LogPrivacyLevel,
    RedactingLogFilter,
    STANDARD_MESSAGE_MAX_CHARS,
    export_sanitized_diagnostics,
    redact_secrets,
    rotate_log_file,
    sanitize_message,
)
from recharge_ai_task.config import AppConfig
from recharge_ai_task.targets import Target

SAMPLE_TARGET = Target("thread", "secret-session-id", "Build service", provider="codex", project_name="demo")


# --- Privacy levels & AppConfig persistence/validation ---


def test_app_config_log_privacy_level_persistence_and_validation() -> None:
    assert AppConfig().log_privacy_level == "standard"

    AppConfig(log_privacy_level="minimal").save()
    assert AppConfig.load().log_privacy_level == "minimal"

    # Load normalizes case and falls back to "standard" for unknown values.
    cfg_path = config.config_path()
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    data["log_privacy_level"] = "  FULL  "
    cfg_path.write_text(json.dumps(data), encoding="utf-8")
    assert AppConfig.load().log_privacy_level == "full"

    data["log_privacy_level"] = "bogus"
    cfg_path.write_text(json.dumps(data), encoding="utf-8")
    assert AppConfig.load().log_privacy_level == "standard"

    # Update validates strictly and normalizes case.
    assert AppConfig.update(log_privacy_level="MINIMAL").log_privacy_level == "minimal"
    with pytest.raises(ValueError, match="log_privacy_level"):
        AppConfig.update(log_privacy_level="everything")


def test_activity_log_respects_minimal_standard_and_full_levels() -> None:
    secret = "sk-proj-1234567890abcdefghijklmnop"
    prompt = f"Use key {secret} to run diagnostics." + ("x" * 2500)
    expected_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:8]

    log = ActivityLog()

    AppConfig.update(log_privacy_level="minimal")
    log.record(SAMPLE_TARGET, "manual", "prompt", "accepted", f"Authorization: Bearer {secret}", prompt)

    AppConfig.update(log_privacy_level="standard")
    log.record(SAMPLE_TARGET, "manual", "prompt", "accepted", f"token={secret}", prompt)

    AppConfig.update(log_privacy_level="full")
    log.record(SAMPLE_TARGET, "manual", "prompt", "accepted", "ok", prompt)

    minimal_row, standard_row, full_row = log.read()

    assert minimal_row["message"] == f"[redacted: {len(prompt)} chars, sha256:{expected_hash}]"
    assert secret not in minimal_row["detail"]
    assert secret not in minimal_row["message"]

    assert secret not in standard_row["detail"]
    assert secret not in standard_row["message"]
    assert len(standard_row["message"]) == STANDARD_MESSAGE_MAX_CHARS
    assert standard_row["message"].endswith("... [truncated]")

    assert secret not in full_row["message"]
    assert len(full_row["message"]) > STANDARD_MESSAGE_MAX_CHARS
    assert len(full_row["message"]) <= FULL_MESSAGE_MAX_CHARS


def test_sanitize_message_handles_empty_and_invalid_level() -> None:
    assert sanitize_message("", LogPrivacyLevel.MINIMAL) == ""
    with pytest.raises(ValueError, match="log_privacy_level"):
        sanitize_message("hello", "invalid")


# --- Credential redaction ---


@pytest.mark.parametrize(
    "raw,leaked",
    [
        ("Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abc", "eyJhbGciOiJIUzI1Ni"),
        ("bearer 0123456789abcdef0123456789abcdef", "0123456789abcdef0123456789abcdef"),
        ("key=sk-1234567890abcdefghijklmnopqrstuv", "sk-1234567890abcdefghijklmnopqrstuv"),
        ("sk-proj-abcdefghijklmnopqrstuvwxyz123456", "abcdefghijklmnopqrstuvwxyz123456"),
        ("sk-ant-api03-abcdefghijklmnopqrstuvwxyz", "api03-abcdefghijklmnopqrstuvwxyz"),
        ("AIzaSyA1234567890123456789012345678901", "AIzaSyA1234567890123456789012345678901"),
        ("ghp_1234567890abcdefghij1234567890abcd", "ghp_1234567890abcdefghij1234567890abcd"),
        ("gho_1234567890abcdefghij1234567890abcd", "gho_1234567890abcdefghij1234567890abcd"),
        ("github_pat_11ABCDEFGH0123456789abcdefghij", "github_pat_11ABCDEFGH0123456789abcdefghij"),
        ("xoxb-123456789012-123456789012-abcdef", "xoxb-123456789012-123456789012-abcdef"),
        ("xoxp-123456789012-123456789012-abcdef", "xoxp-123456789012-123456789012-abcdef"),
        ("AKIAIOSFODNN7EXAMPLE", "AKIAIOSFODNN7EXAMPLE"),
        ("-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEAsecret\n-----END RSA PRIVATE KEY-----", "MIIEpAIBAAKCAQEAsecret"),
        ("https://alice:s3cr3tp4ss@git.example.com/org/repo.git", "s3cr3tp4ss"),
        ("api_key=custom_secret_value_123", "custom_secret_value_123"),
        ("password: 'hunter2_password'", "hunter2_password"),
        ('{"access_token": "tok_live_987654321"}', "tok_live_987654321"),
        ("CLIENT_SECRET=my_client_secret_99", "my_client_secret_99"),
    ],
)
def test_redact_secrets_scrubs_credentials(raw: str, leaked: str) -> None:
    scrubbed = redact_secrets(raw)
    assert leaked not in scrubbed
    assert "[REDACTED:" in scrubbed


@pytest.mark.parametrize(
    "text",
    [
        "The token limit is 4096 tokens per request.",
        "Configure passwordless SSH authentication and API key rotation.",
        "This secret sauce recipe works well for tests.",
        "Connect to https://example.com:8080/status or ssh://git@github.com/org/repo.git",
        "token = None, password = False, secret = $MY_SECRET, api_key = os.environ['KEY']",
        "Bearer token header format is documented in RFC 6750.",
        "Unicode ✓ ordinary message",
    ],
)
def test_redact_secrets_preserves_ordinary_text(text: str) -> None:
    assert redact_secrets(text) == text


def test_redacting_log_filter_scrubs_formatted_record() -> None:
    flt = RedactingLogFilter()
    rec = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Request failed with key %s",
        args=("sk-proj-1234567890abcdefghijklmnop",),
        exc_info=None,
    )
    assert flt.filter(rec) is True
    assert "sk-proj-" not in rec.getMessage()
    assert "[REDACTED:api_key]" in rec.getMessage()


# --- Log rotation ---


def test_rotate_log_file_caps_backups_and_preserves_private_mode(tmp_path: Path) -> None:
    log_file = tmp_path / "tray.log"
    log_file.write_text("small", encoding="utf-8")
    os.chmod(log_file, 0o644)

    # Below threshold: no rotation, but existing loose mode is tightened.
    assert rotate_log_file(log_file, max_bytes=100, backups=2) is False
    assert stat.S_IMODE(os.lstat(log_file).st_mode) == 0o600

    for idx in range(4):
        log_file.write_text(f"generation-{idx}-" + ("a" * 120), encoding="utf-8")
        os.chmod(log_file, 0o644)
        assert rotate_log_file(log_file, max_bytes=100, backups=2) is True

    assert not log_file.exists()
    gen1 = log_file.with_name("tray.log.1")
    gen2 = log_file.with_name("tray.log.2")
    gen3 = log_file.with_name("tray.log.3")
    assert gen1.read_text(encoding="utf-8").startswith("generation-3-")
    assert gen2.read_text(encoding="utf-8").startswith("generation-2-")
    assert not gen3.exists()
    assert stat.S_IMODE(os.lstat(gen1).st_mode) == 0o600
    assert stat.S_IMODE(os.lstat(gen2).st_mode) == 0o600

    # backups=0 removes the oversized file without keeping backups.
    log_file.write_text("x" * 120, encoding="utf-8")
    assert rotate_log_file(log_file, max_bytes=100, backups=0) is True
    assert not log_file.exists()

    # Symlinks are never rotated or chmodded through.
    victim = tmp_path / "victim.log"
    victim.write_text("y" * 150, encoding="utf-8")
    os.chmod(victim, 0o644)
    link = tmp_path / "link.log"
    link.symlink_to(victim)
    assert rotate_log_file(link, max_bytes=10, backups=2) is False
    assert stat.S_IMODE(os.lstat(victim).st_mode) == 0o644

    with pytest.raises(ValueError):
        rotate_log_file(log_file, max_bytes=0)
    with pytest.raises(ValueError):
        rotate_log_file(log_file, backups=-1)


def test_tray_setup_logging_rotates_and_attaches_redaction_filter() -> None:
    root_logger = logging.getLogger()
    saved_handlers = list(root_logger.handlers)
    saved_level = root_logger.level
    try:
        root_logger.handlers.clear()
        log_path = config.config_dir() / "tray.log"
        log_path.write_text("old" * 800_000, encoding="utf-8")
        tray._setup_logging()
        rotated = config.config_dir() / "tray.log.1"
        assert rotated.exists()
        assert stat.S_IMODE(os.lstat(rotated).st_mode) == 0o600
        assert stat.S_IMODE(os.lstat(log_path).st_mode) == 0o600
        logging.getLogger("recharge-ai-task.tray").info("token=%s", "super_secret_tray_token")
        for handler in root_logger.handlers:
            handler.flush()
        contents = log_path.read_text(encoding="utf-8")
        assert "super_secret_tray_token" not in contents
        assert "[REDACTED:secret]" in contents
    finally:
        for handler in list(root_logger.handlers):
            handler.close()
        root_logger.handlers[:] = saved_handlers
        root_logger.setLevel(saved_level)


# --- Sanitized diagnostic export ---


def test_export_sanitized_diagnostics_redacts_and_respects_privacy(tmp_path: Path) -> None:
    # Empty config root does not create stray files.
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    empty_bundle = export_sanitized_diagnostics(empty_dir)
    assert empty_bundle["activity"] == []
    assert not (empty_dir / "delivery.sqlite").exists()

    secret = "sk-ant-api03-secretvalue1234567890"
    AppConfig(
        provider="codex",
        codex_path="/usr/bin/codex",
        codex_args=["--api-key", secret],
        continue_prompt=f"Continue with {secret}",
        log_privacy_level="full",
        desktop_targets=[{"kind": "thread", "id": "t1", "title": "Chat", "provider": "codex"}],
    ).save()
    ActivityLog().record(
        Target("thread", "t1", f"Key {secret}", provider="codex", project_name="proj"),
        "manual",
        "prompt",
        "accepted",
        f"Authorization: Bearer {secret}",
        "Sensitive prompt body",
        privacy_level=LogPrivacyLevel.FULL,
    )

    # Under minimal mode, diagnostic export re-redacts previously stored FULL rows and config prompt.
    AppConfig.update(log_privacy_level="minimal")
    bundle = export_sanitized_diagnostics()
    serialized = json.dumps(bundle)
    assert secret not in serialized
    assert "Sensitive prompt body" not in serialized
    assert "--api-key" not in serialized
    assert "/usr/bin/codex" not in serialized
    assert bundle["privacy_level"] == "minimal"
    assert bundle["providers"]["configured"] == ["codex"]
    assert bundle["providers"]["target_counts"] == {"codex": 1}
    assert bundle["activity"][0]["message"].startswith("[redacted: ")
    assert "[REDACTED:" in bundle["activity"][0]["detail"]
    assert "[REDACTED:" in bundle["activity"][0]["title"]


def test_cli_diagnostics_writes_private_sanitized_json(tmp_path: Path) -> None:
    secret = "ghp_1234567890abcdefghij1234567890abcd"
    AppConfig(continue_prompt=f"Resume using {secret}", log_privacy_level="standard").save()
    out_file = tmp_path / "diag.json"
    assert cli.main(["diagnostics", "--output", str(out_file), "--limit", "50"]) == 0
    assert stat.S_IMODE(os.lstat(out_file).st_mode) == 0o600
    parsed = json.loads(out_file.read_text(encoding="utf-8"))
    assert parsed["schema_version"] == 1
    assert secret not in out_file.read_text(encoding="utf-8")
