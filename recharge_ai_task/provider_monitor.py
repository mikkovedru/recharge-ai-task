"""Provider-scoped monitoring presentation; no quota fetches or delivery side effects."""
from datetime import datetime, timezone
from .config import PROVIDERS, PROVIDER_SHORT_NAMES, TERMINAL_PROVIDERS
from .delivery_policy import Usage, effective_limit
from .quota import (
    active_quota_windows,
    disabled_window_reason,
    quota_blocked,
    quota_partially_exhausted,
    quota_windows,
)
from .status_display import watch_check_summary, send_schedule_summary

NAMES = PROVIDER_SHORT_NAMES


def observations(runtime):
    runtime = runtime or {}
    progress = runtime.get('watch_progress') or {}
    if isinstance(progress.get('providers'), dict):
        return progress['providers']
    provider = (runtime.get('watch_settings') or {}).get('provider', 'codex')
    return {provider: progress} if runtime.get('desktop_watch') and provider in PROVIDERS else {}


def scoped_runtime(runtime, provider):
    if runtime is None:
        return None
    result = dict(runtime)
    progress = observations(runtime).get(provider)
    if progress is None:
        result.update(desktop_watch=False, watch_requested=False)
    result['watch_progress'] = progress or {}
    return result


def statistics(targets, config, usage):
    messages = goals = used_messages = used_goals = uncertain = 0
    for target in targets:
        allowed = {}
        prompt, goal = target.signal_actions()
        for action, enabled in (("prompt", prompt), ("goal", goal)):
            value = usage.get((target.key, action), Usage())
            if action == "prompt":
                used_messages += value.used
            else:
                used_goals += value.used
            uncertain += value.uncertain
            limit = effective_limit(target, action, config) if enabled else 0
            allowed[action] = enabled and (limit is None or value.used < limit)
        messages += allowed["prompt"]
        goals += allowed["goal"]
    return dict(targets=len(targets), messages=messages, goals=goals,
                used_messages=used_messages, used_goals=used_goals, uncertain=uncertain)


def provider_status(provider, *, targets, config, usage, quota=None, error='', notices='',
                    checked_at=None, runtime=None, installed=True, now=0, usage_error=''):
    if provider in ('opencode', 'gemini'):
        # Dashboard chats exist, but there is no shared quota to report.
        if provider == 'gemini':
            from .google_ai import limitation
            LIMITATION = limitation('gemini')
            plan = 'Gemini API account'
        else:
            from .opencode import LIMITATION
            plan = 'Model provider (OpenCode config)'
        from .terminal_status import live_observations, observation_lines
        sessions = live_observations(provider)
        # Dashboard accounting for selected chats, without quota claims.
        selected = [t for t in targets if t.provider == provider]
        try:
            from .followup_queue import pending_counts
            followup_map = pending_counts()
            queued_followups = sum(followup_map.get(t.key, 0) for t in selected)
        except Exception:
            queued_followups = 0
        try:
            counts = statistics(selected, config, usage)
        except (ValueError, TypeError) as exc:
            usage_error = str(exc)
            counts = dict(targets=len(selected), messages=0, goals=0, used_messages=0, used_goals=0, uncertain=0)
        enabled = counts['messages'] + counts['goals'] + queued_followups > 0
        scoped = scoped_runtime(runtime, provider)
        check, check_detail = watch_check_summary(scoped, now)
        recovery, countdown, actions = send_schedule_summary(scoped, now, config.grace_seconds)
        if scoped and not scoped.get('desktop_watch') and not scoped.get('restarting'):
            check, check_detail = 'Not monitored', f'Start monitoring to resume quota-stopped {NAMES[provider]} chats and dispatch queued follow-ups.'
        noun = "target" if counts["targets"] == 1 else "targets"
        details = f"{counts['targets']} selected {noun} · {counts['messages']} message actions with allowance remaining"
        if queued_followups:
            details += f" · {queued_followups} queued next"
        stats = f"Used: {counts['used_messages']} messages · {counts['used_goals']} Goal activations · {counts['uncertain']} unconfirmed"
        if usage_error:
            stats = 'Usage statistics unavailable: ' + usage_error
        notices = LIMITATION
        observed = observation_lines(sessions, now)
        if observed:
            notices += "\nWrapped sessions:\n" + "\n".join(observed)
        level = 'warning' if any(s['state'] in ('waiting', 'native') for s in sessions) else 'enabled' if enabled else 'off'
        if usage_error or counts['uncertain']:
            level = 'warning'
        return dict(provider=provider, terminal_only=False, state=level, installed=installed or bool(sessions),
                    terminal_observations=observed, plan=plan,
                    windows=[], availability='No shared quota — provider decides limits',
                    freshness='No shared quota observation for this provider',
                    error='', notices=notices, check=check, check_detail=check_detail,
                    recovery=recovery, countdown=countdown, actions=actions, selection=details,
                    stats=stats, enabled=enabled, monitored=bool(scoped and scoped.get('desktop_watch')),
                    counts=counts, credits='', command=f'recharge-ai-task run --provider {provider}')
    if provider in TERMINAL_PROVIDERS:
        from .google_ai import limitation
        LIMITATION = limitation(provider)
        from .terminal_status import live_observations, observation_lines
        sessions = live_observations(provider)
        level = 'warning' if any(s['state'] in ('waiting', 'native') for s in sessions) else 'enabled' if sessions else 'off'
        return dict(provider=provider, terminal_only=True, state=level, installed=installed or bool(sessions),
                    terminal_observations=observation_lines(sessions, now),
                    enabled=False, monitored=False, selection='Wrapped interactive terminals only; no dashboard targets.',
                    error='', notices=LIMITATION, command=f'recharge-ai-task run --provider {provider}')
    selected = [t for t in targets if t.provider == provider]
    try:
        from .followup_queue import pending_counts
        followup_map = pending_counts()
        queued_followups = sum(followup_map.get(t.key, 0) for t in selected)
    except Exception:
        queued_followups = 0
    try:
        counts = statistics(selected, config, usage)
    except (ValueError, TypeError) as exc:
        usage_error = str(exc)
        counts = dict(targets=len(selected), messages=0, goals=0, used_messages=0, used_goals=0, uncertain=0)
    enabled = counts['messages'] + counts['goals'] + queued_followups > 0
    state = 'enabled' if enabled else 'off'
    if error:state = 'error' if enabled else 'warning'
    elif notices or usage_error or counts['uncertain']:state = 'warning'
    elif quota and (quota_blocked(quota) or any(w.used_percent >= 85 for w in active_quota_windows(quota))):state = 'warning'
    elif checked_at and now-checked_at>max(45,config.poll_seconds*2):state='warning'
    scoped = scoped_runtime(runtime, provider)
    check, check_detail = watch_check_summary(scoped, now)
    recovery, countdown, actions = send_schedule_summary(scoped, now, config.grace_seconds)
    if scoped and not scoped.get('desktop_watch') and not scoped.get('restarting'):
        check, check_detail = 'Not monitored', 'Start monitoring with a target from this provider selected.'
    if not installed and not selected:
        check, check_detail = 'Not detected', 'Install this provider or open a supported native app.'
    freshness = ('Updated ' + datetime.fromtimestamp(checked_at, timezone.utc).astimezone().strftime('%H:%M:%S') +
                 f' · {max(0,int(now-checked_at))}s ago') if checked_at else 'No successful quota observation yet'
    if error and quota:freshness = 'Last known quota · current refresh failed · ' + freshness
    elif checked_at and now-checked_at>max(45,config.poll_seconds*2):freshness='Stale quota observation · '+freshness
    windows = []
    if quota:
        for window in quota_windows(quota):
            name = window.label or ('5-hour' if window.window_duration_mins==300 else 'Weekly' if window.window_duration_mins==10080 else f'{window.window_duration_mins}-minute')
            if getattr(window, 'disabled', False):
                windows.append((name, None, disabled_window_reason(quota, window)))
                continue
            if window.resets_at:
                seconds=max(0,int(window.resets_at-now));days,remainder=divmod(seconds,86400);hours,remainder=divmod(remainder,3600);minutes,seconds=divmod(remainder,60)
                reset=datetime.fromtimestamp(window.resets_at, timezone.utc).astimezone().strftime('%a %d %b %H:%M:%S')
                timing=f'resets {reset} ({str(days)+"d " if days else ""}{hours:02}:{minutes:02}:{seconds:02})'
            else:timing='window not started'
            windows.append((name, window.used_percent, timing))
    partial = quota_partially_exhausted(quota) if quota else []
    availability = ('Quota unavailable' if error or quota is None else
                    'Quota exhausted' if quota_blocked(quota) else
                    f"Quota available ({', '.join(partial)} exhausted)" if partial else
                    'Quota available')
    noun = "target" if counts["targets"] == 1 else "targets"
    details = f"{counts['targets']} selected {noun} · {counts['messages']} message / {counts['goals']} Goal actions with allowance remaining"
    if queued_followups:
        details += f" · {queued_followups} queued next"
    stats = f"Used: {counts['used_messages']} messages · {counts['used_goals']} Goal activations · {counts['uncertain']} unconfirmed"
    if usage_error:stats='Usage statistics unavailable: '+usage_error
    return dict(provider=provider, state=state, counts=counts, enabled=enabled,
        plan=quota.plan_type if quota else 'Unavailable', windows=windows,
        availability=availability,
        error=error, notices=notices, freshness=freshness, check=check, check_detail=check_detail,
        recovery=recovery, countdown=countdown, actions=actions, selection=details, stats=stats,
        monitored=bool(scoped and scoped.get('desktop_watch')), installed=installed,
        credits=('Additional credits are available' + (' · backend still reports a limit' if quota.rate_limit_reached or quota.spend_control_reached else
                 ' · usable without waiting for the included window reset')) if quota and (quota.has_credits or quota.unlimited_credits) else '')
