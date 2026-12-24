"""Comprehensive hardening tests for terminal output parsing (Review item 6.3)."""

from __future__ import annotations

import datetime as dt
import json
from zoneinfo import ZoneInfo

import pytest

from recharge_ai_task.parser import (
    LimitWatcher,
    TerminalBuffer,
    detect_limit_event,
    parse_absolute_time,
    parse_duration,
    resolve_reset_at,
    strip_ansi,
)

UTC = dt.timezone.utc
NY = ZoneInfo("America/New_York")
HELSINKI = ZoneInfo("Europe/Helsinki")
BASE_NOW = dt.datetime(2026, 11, 6, 14, 0, tzinfo=UTC)


# --- ANSI / OSC / CSI / CR streaming tests ---


def test_strip_ansi_removes_csi_osc_dcs_and_esc_sequences() -> None:
    raw = (
        "\x1b]0;Window Title\x07"
        "\x1b]8;;https://example.com\x1b\\link\x1b]8;;\x1b\\"
        "\x1bP1$qm\x1b\\"
        "\x1b(B\x1b[38;5;196;1mYou've hit your usage limit.\x1b[0m"
        "\x9b32m Try again in 5 minutes.\x9b0m"
    )
    cleaned = strip_ansi(raw)
    assert cleaned == "linkYou've hit your usage limit. Try again in 5 minutes."


def test_split_csi_and_osc_across_chunk_boundaries() -> None:
    banner = (
        "\x1b]0;Codex CLI\x07"
        "\x1b]8;;https://status.example\x1b\\"
        "\x1b[31;1mYou've hit your usage limit.\x1b[0m "
        "\x1b[33mTry again in 2 hours.\x1b[0m\n"
    )
    watcher = LimitWatcher()
    detected = None
    for ch in banner:
        result = watcher.feed(ch, now=BASE_NOW)
        if result is not None:
            assert detected is None
            detected = result
    assert detected is not None
    assert detected == (int((BASE_NOW + dt.timedelta(hours=2)).timestamp()), "2 hours")


def test_split_osc_st_terminator_across_chunks() -> None:
    buf = TerminalBuffer()
    assert buf.feed("\x1b]8;;https://example.com\x1b") == ""
    assert buf.feed("\\You've hit your usage limit. Try again in 10 minutes.\x1b]8;;\x1b") == (
        "You've hit your usage limit. Try again in 10 minutes."
    )
    assert buf.feed("\\") == "You've hit your usage limit. Try again in 10 minutes."


def test_carriage_return_overwrites_and_erase_line() -> None:
    buf = TerminalBuffer()
    buf.feed("Downloading 10%\rDownloading 90%")
    assert buf.text == "Downloading 90%"

    buf.feed("\r\x1b[2KYou've hit your usage limit. Try again in 5 minutes.")
    assert buf.text == "You've hit your usage limit. Try again in 5 minutes."

    buf.feed("\r\x1b[2KAll clear")
    assert buf.text == "All clear"

    # Split CRLF across chunks commits a newline rather than overwriting.
    buf.reset()
    buf.feed("Line one\r")
    buf.feed("\nLine two")
    assert buf.text == "Line one\nLine two"

    # Backspace and erase-to-end-of-line (CSI 0K) / start-of-line (CSI 1K).
    buf.reset()
    buf.feed("abXd\b\bc\x1b[0K")
    assert buf.text == "abc"
    buf.reset()
    buf.feed("hello world\r\x1b[1K!")
    assert buf.text == "!ello world"


def test_stale_banner_overwritten_via_cr_erase_does_not_trigger() -> None:
    watcher = LimitWatcher()
    assert watcher.feed("Spinner...\rYou've hit your usage limit. Try again in 5 minutes.\r\x1b[2KRecovered!\n", now=BASE_NOW) is None


def test_malformed_csi_and_unterminated_osc_do_not_hide_later_lines() -> None:
    buf = TerminalBuffer()
    buf.feed("\x1b[31\nVisible line\n")
    assert "Visible line" in buf.text

    buf.reset()
    buf.feed("\x1b]0;" + ("x" * 5000))
    buf.feed("\nAfter overflow\n")
    assert "After overflow" in buf.text


# --- Repeated banners & deduplication ---


def test_repeated_identical_banner_triggers_once() -> None:
    watcher = LimitWatcher()
    banner = "You've hit your usage limit. Try again in 15 minutes.\n"
    first = watcher.feed(banner, now=BASE_NOW)
    assert first is not None
    assert watcher.feed(banner, now=BASE_NOW + dt.timedelta(seconds=2)) is None
    assert watcher.feed("ordinary redraw\n", now=BASE_NOW + dt.timedelta(seconds=3)) is None

    watcher.reset()
    assert watcher.feed(banner, now=BASE_NOW + dt.timedelta(seconds=10)) is not None


def test_repeated_banners_pick_latest_active_timestamp() -> None:
    watcher = LimitWatcher()
    text = (
        "You've hit your usage limit. Try again at 3:00 PM UTC.\n"
        "You've hit your usage limit. Try again at 5:00 PM UTC.\n"
    )
    result = watcher.feed(text, now=BASE_NOW)
    expected_5pm = int(dt.datetime(2026, 11, 6, 17, 0, tzinfo=UTC).timestamp())
    assert result == (expected_5pm, "5:00 PM UTC")

    # An earlier timestamp repeated after a later active timestamp does not downgrade or re-trigger.
    assert watcher.feed("You've hit your usage limit. Try again at 4:00 PM UTC.\n", now=BASE_NOW) is None

    # A strictly later timestamp updates and triggers again.
    later = watcher.feed("You've hit your usage limit. Try again at 6:00 PM UTC.\n", now=BASE_NOW)
    expected_6pm = int(dt.datetime(2026, 11, 6, 18, 0, tzinfo=UTC).timestamp())
    assert later == (expected_6pm, "6:00 PM UTC")


# --- Stale output vs fresh quota signal ---


def test_stale_historical_banner_with_newer_normal_output_is_ignored() -> None:
    text = (
        "You've hit your usage limit. Try again in 5 minutes.\n"
        "Resumed work on parser hardening.\n"
        "Updated test fixtures and ran pytest.\n"
        "All checks passed.\n"
    )
    assert LimitWatcher().feed(text, now=BASE_NOW) is None


def test_stale_banner_followed_by_fresh_banner_detects_only_fresh() -> None:
    watcher = LimitWatcher()
    old = "You've hit your usage limit. Try again in 2 hours.\n"
    assert watcher.feed(old, now=BASE_NOW) is not None

    normal = (
        "Continuing work after reset.\n"
        "Refactored the request handler.\n"
        "Verified integration tests pass.\n"
    )
    assert watcher.feed(normal, now=BASE_NOW) is None

    # Even the same wording after substantial normal work represents a fresh limit event.
    fresh = watcher.feed("You've hit your usage limit. Try again in 10 minutes.\n", now=BASE_NOW)
    assert fresh == (int((BASE_NOW + dt.timedelta(minutes=10)).timestamp()), "10 minutes")


def test_fresh_banner_with_short_ui_footer_chrome_still_detects() -> None:
    text = (
        "You've hit your usage limit. Try again in 30 minutes.\n"
        "Purchase more credits or upgrade your plan.\n"
        "Visit https://platform.openai.com/usage\n"
        "Press Esc to exit\n"
    )
    result = LimitWatcher().feed(text, now=BASE_NOW)
    assert result == (int((BASE_NOW + dt.timedelta(minutes=30)).timestamp()), "30 minutes")


# --- Multiline responses ---


def test_multiline_provider_error_responses() -> None:
    codex_box = (
        "╭───────────────────────────────────────────────╮\n"
        "│ You've hit your usage limit for GPT-5.        │\n"
        "│ Please try again at 4:30 PM UTC.              │\n"
        "╰───────────────────────────────────────────────╯\n"
    )
    ev = detect_limit_event(codex_box, now=BASE_NOW)
    assert ev is not None
    assert ev.provider == "codex"
    assert ev.reset_at == int(dt.datetime(2026, 11, 6, 16, 30, tzinfo=UTC).timestamp())

    gemini_multi = (
        "Error: Quota exceeded (RESOURCE_EXHAUSTED)\n"
        "Model: gemini-2.5-pro\n"
        "Resets in 1h 20m 30s.\n"
    )
    ev_g = detect_limit_event(gemini_multi, now=BASE_NOW)
    assert ev_g is not None
    assert ev_g.reset_at == int((BASE_NOW + dt.timedelta(hours=1, minutes=20, seconds=30)).timestamp())

    # Blank line breaks multiline joining so unrelated later text is not stitched onto a banner.
    unlinked = (
        "Usage limit reached.\n"
        "\n"
        "Unrelated retry note: try again in 5 minutes.\n"
    )
    assert LimitWatcher().feed(unlinked, now=BASE_NOW) is None


# --- False positives: quoted errors, code blocks, ordinary prose ---


@pytest.mark.parametrize(
    "text",
    [
        "The docs mention a usage limit of 100 requests/hour. Try again in 5 minutes.\n",
        "When users encounter a rate limit, tell them to try again in 30 seconds.\n",
        "For example, if you see 'You've hit your usage limit. Try again in 5 minutes.', back off.\n",
        "Explain what usage limit reached means and why it says try again in 10 minutes.\n",
        "Note: the API rate limit resets hourly; try again in 1 hour.\n",
        '> "You\'ve hit your usage limit. Try again in 5 minutes."\n',
        "> rate limit exceeded. Try again in 2 minutes.\n",
        '"You\'ve hit your usage limit. Try again in 5 minutes."\n',
        "`Usage limit reached. Try again in 5 minutes.`\n",
        "// You've hit your usage limit. Try again in 5 minutes.\n",
        "# Rate limit exceeded. Try again in 2 minutes.\n",
        "const err = \"Usage limit reached. Try again in 5 minutes.\";\n",
        "```\nYou've hit your usage limit. Try again in 5 minutes.\n```\n",
        "~~~\nError: Quota exceeded. Resets in 10 minutes.\n~~~\n",
        "The error was:\n\"You've hit your usage limit.\nTry again in 5 minutes.\"\n",
    ],
)
def test_prose_quotes_comments_and_code_blocks_are_rejected(text: str) -> None:
    assert LimitWatcher().feed(text, now=BASE_NOW) is None


@pytest.mark.parametrize("bad_duration", ["1 moment", "5 meters", "500ms", "0 seconds", "3 steps", ""])
def test_parse_duration_rejects_non_durations(bad_duration: str) -> None:
    with pytest.raises(ValueError):
        parse_duration(bad_duration)


def test_parse_duration_supports_compact_and_decimal() -> None:
    assert parse_duration("139h4m36s") == dt.timedelta(hours=139, minutes=4, seconds=36)
    assert parse_duration("34.5 seconds") == dt.timedelta(seconds=34.5)
    assert parse_duration("2 hrs, and 30 min.") == dt.timedelta(hours=2, minutes=30)


# --- Timezone, UTC offset, midnight rollover, and DST transitions ---


@pytest.mark.parametrize(
    "text,now,expected_iso",
    [
        ("2026-11-06T15:30:00Z", BASE_NOW, "2026-11-06T15:30:00+00:00"),
        ("2026-11-06T15:30:00.123456789Z", BASE_NOW, "2026-11-06T15:30:00.123456+00:00"),
        ("2026-11-06T17:30:00+02:00", BASE_NOW, "2026-11-06T15:30:00+00:00"),
        ("3:45 PM UTC", dt.datetime(2026, 11, 6, 16, 0, tzinfo=HELSINKI), "2026-11-06T15:45:00+00:00"),
        ("3:45pm (UTC)", BASE_NOW, "2026-11-06T15:45:00+00:00"),
        ("3:45 PM GMT-05:30", BASE_NOW, "2026-11-06T21:15:00+00:00"),
        ("3:45 PM +0200", BASE_NOW, "2026-11-07T13:45:00+00:00"),
        # Target offset crosses midnight relative to UTC now.
        ("00:30 UTC", dt.datetime(2026, 11, 6, 23, 45, tzinfo=UTC), "2026-11-07T00:30:00+00:00"),
        ("01:30 +02:00", dt.datetime(2026, 11, 6, 23, 0, tzinfo=UTC), "2026-11-06T23:30:00+00:00"),
        # Spring forward in America/New_York (2026-03-08): 01:30 EST -> 03:30 EDT is 1 hour.
        ("03:30 (America/New_York)", dt.datetime(2026, 3, 8, 6, 30, tzinfo=UTC), "2026-03-08T07:30:00+00:00"),
        # Nonexistent spring-forward gap time (02:30 NY) stays in the future.
        ("02:30 (America/New_York)", dt.datetime(2026, 3, 8, 6, 30, tzinfo=UTC), "2026-03-08T07:30:00+00:00"),
        # Fall back in America/New_York (2026-11-01): 01:45 EDT -> 01:30 EST (fold=1, 45 min later).
        ("01:30 (America/New_York)", dt.datetime(2026, 11, 1, 5, 45, tzinfo=UTC), "2026-11-01T06:30:00+00:00"),
        # Year rollover for dated timestamp without year.
        ("Jan 2 at 1am (UTC)", dt.datetime(2026, 11, 6, 14, 0, tzinfo=UTC), "2027-01-02T01:00:00+00:00"),
        # Leap-day rollover without year.
        ("Feb 29, 10:00 AM UTC", dt.datetime(2024, 3, 1, 12, 0, tzinfo=UTC), "2025-03-01T10:00:00+00:00"),
    ],
)
def test_parse_absolute_time_timezones_and_dst(
    text: str, now: dt.datetime, expected_iso: str
) -> None:
    parsed = parse_absolute_time(text, now=now)
    assert int(parsed.timestamp()) == int(dt.datetime.fromisoformat(expected_iso).timestamp())


def test_parse_absolute_time_rejects_invalid_inputs() -> None:
    for bad in ("someday", "your convenience", "10am (No/Such_Zone)", "2026-11-06 25:00", "3pm +99:00"):
        with pytest.raises(ValueError):
            parse_absolute_time(bad, now=BASE_NOW)


def test_watcher_handles_iso_timestamp_with_fractional_seconds_and_z() -> None:
    result = LimitWatcher().feed(
        "You've hit your usage limit. Try again at 2026-11-06T16:15:00.500Z.\n",
        now=BASE_NOW,
    )
    assert result == (
        int(dt.datetime(2026, 11, 6, 16, 15, 0, 500000, tzinfo=UTC).timestamp()),
        "2026-11-06T16:15:00.500Z",
    )


# --- Structured native events & provider-specific signatures ---


@pytest.mark.parametrize(
    "payload,expected_provider,expected_reset",
    [
        (
            {"type": "error", "code": "rate_limit_reached", "provider": "codex", "resets_at": "2026-11-06T15:00:00Z"},
            "codex",
            int(dt.datetime(2026, 11, 6, 15, 0, tzinfo=UTC).timestamp()),
        ),
        (
            {"type": "rate_limit_event", "status": "rejected", "provider": "claude", "resets_at": "2026-11-06T15:45:00Z"},
            "claude",
            int(dt.datetime(2026, 11, 6, 15, 45, tzinfo=UTC).timestamp()),
        ),
        (
            {"schemaVersion": 1, "type": "usage_limit_reached", "reason": "tier_limit"},
            "muse",
            None,
        ),
        (
            {"error": {"status": "RESOURCE_EXHAUSTED", "code": 429, "details": [{"retryDelay": "34.5s"}]}},
            "gemini",
            int((BASE_NOW + dt.timedelta(seconds=34.5)).timestamp()),
        ),
        (
            {"event": "quota_exhausted", "provider": "antigravity", "resetsAt": "2026-11-06T16:00:00+00:00"},
            "antigravity",
            int(dt.datetime(2026, 11, 6, 16, 0, tzinfo=UTC).timestamp()),
        ),
        (
            {"type": "error", "provider": "opencode", "error": {"type": "too_many_requests", "retry_after": 180}},
            "opencode",
            int((BASE_NOW + dt.timedelta(seconds=180)).timestamp()),
        ),
    ],
)
def test_structured_provider_events(payload: dict, expected_provider: str, expected_reset: int | None) -> None:
    ev = detect_limit_event(json.dumps(payload) + "\n", now=BASE_NOW)
    assert ev is not None
    assert ev.source == "structured_event"
    assert ev.provider == expected_provider
    assert ev.reset_at == expected_reset


def test_allowed_structured_event_does_not_trigger() -> None:
    allowed = json.dumps({"type": "rate_limit_event", "status": "allowed", "provider": "claude"}) + "\n"
    assert LimitWatcher().feed_event(allowed, now=BASE_NOW) is None


def test_structured_event_takes_priority_over_banner_text() -> None:
    text = (
        "Usage limit. Try again in 2 minutes.\n"
        + json.dumps({"type": "error", "code": "rate_limit_reached", "provider": "codex", "resets_at": "2026-11-06T18:00:00Z"})
        + "\n"
    )
    ev = detect_limit_event(text, now=BASE_NOW)
    assert ev is not None
    assert ev.source == "structured_event"
    assert ev.reset_at == int(dt.datetime(2026, 11, 6, 18, 0, tzinfo=UTC).timestamp())


@pytest.mark.parametrize(
    "line,expected_provider,has_reset",
    [
        ("You've hit your usage limit. Try again in 2 hours.\n", "codex", True),
        ("You've hit your session limit · resets 3:45pm (UTC)\n", "claude", True),
        ("You've hit your weekly limit · resets Nov 12 at 3pm (UTC)\n", "claude", True),
        ("agent loop failed: usage limit reached\n", "muse", False),
        ("Individual quota reached. Resets in 139h4m36s.\n", "gemini", True),
        ("Quota exceeded. Try again in 1 minute.\n", "antigravity", True),
        ("Rate limit reached; try again in 2 seconds\n", "opencode", True),
        ("Quota exceeded; retry after 3 minutes\n", "opencode", True),
    ],
)
def test_provider_specific_banners(line: str, expected_provider: str, has_reset: bool) -> None:
    ev = detect_limit_event(line, now=BASE_NOW)
    assert ev is not None
    assert ev.source == "provider_banner"
    assert ev.provider == expected_provider
    assert (ev.reset_at is not None) is has_reset


def test_claude_native_owned_recovery_overrides_limit_banner() -> None:
    watcher = LimitWatcher(provider="claude")
    assert watcher.feed("You've hit your limit · resets 3pm (UTC)\n", now=BASE_NOW) is not None
    assert watcher.feed("Continuing automatically at 3pm · Esc to cancel\n", now=BASE_NOW) is None
    assert watcher.native_owned


def test_provider_scoped_watcher_ignores_other_provider_structured_event() -> None:
    watcher = LimitWatcher(provider="codex")
    other = json.dumps({"event": "quota_exhausted", "provider": "antigravity", "resetsAt": "2026-11-06T16:00:00Z"}) + "\n"
    assert watcher.feed_event(other, now=BASE_NOW) is None


def test_resolve_reset_at_prefers_quota_api_on_tie_and_max_otherwise() -> None:
    now_ts = int(dt.datetime.now(UTC).timestamp())
    wake_at, source = resolve_reset_at(now_ts + 120, now_ts + 120, grace_seconds=30)
    assert wake_at == now_ts + 150
    assert source == "quota API"

    wake_at2, source2 = resolve_reset_at(now_ts + 300, now_ts + 120, grace_seconds=10)
    assert wake_at2 == now_ts + 310
    assert source2 == "terminal message"

    with pytest.raises(RuntimeError):
        resolve_reset_at(None, None, grace_seconds=60)
