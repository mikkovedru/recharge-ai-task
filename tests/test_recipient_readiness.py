"""Cached previews must follow allowance ordering and native Goal gating."""
from dataclasses import replace

import pytest

from recharge_ai_task.config import AppConfig
from recharge_ai_task.delivery_policy import Usage
from recharge_ai_task.recipient_readiness import recipient_readiness
from recharge_ai_task.recipient_readiness import target_health
from recharge_ai_task.targets import Target

T = Target('thread', 'fixture', 'Fixture', instance='/fixture', endpoint='/fixture/ipc/ipc.sock',
           task_status='Idle', goal_status='Usage limited', send_prompt=True, send_goal=True)


def preview(target=T, config=None, usage=None, message='Continue', **kwargs):
    return {a.action: a for a in recipient_readiness(target, config or AppConfig(), usage or {}, message, **kwargs).actions}


@pytest.mark.parametrize('changes,healthy', [
    ({},True),
    ({'send_prompt':False,'send_goal':False},False),
    ({'goal_status':'Active','task_status':'Running'},True),
    ({'goal_status':'Active','task_status':'Idle'},True),
    ({'goal_status':'Paused'},False),
    ({'goal_limit':0},True),
    ({'send_prompt':False,'goal_limit':0},False),
    ({'send_prompt':False,'goal_status':'Paused'},False),
    ({'endpoint':''},False),
    ({'goal_status':'Unavailable'},False),
    ({'send_prompt':False,'goal_status':'Unavailable'},False),
])
def test_target_health_distinguishes_running_from_blocked(changes,healthy):
    target=replace(T,**changes)
    readiness=recipient_readiness(target,AppConfig(),{},'Continue')
    assert target_health(target,readiness)==healthy


@pytest.mark.parametrize('status', ['Paused', 'Blocked', 'Budget limited', 'Complete'])
def test_protected_goal_skips_automatic_message_but_allows_explicit_manual_message(status):
    actions = preview(replace(T, goal_status=status))
    assert actions['goal'].state == 'passive'
    assert actions['prompt'].state == 'passive' and actions['prompt'].issue == 'goal_status'
    assert preview(replace(T, send_goal=False, goal_status=status), manual=True)['prompt'].ready


def test_chat_without_goal_can_receive_a_message():
    actions = preview(replace(T, goal_status='No goal'))
    assert actions['goal'].state == 'passive' and actions['prompt'].ready


@pytest.mark.parametrize('task', ['Running', 'Waiting for input', 'Waiting for approval', 'Waiting for approval / Waiting for input'])
def test_running_goal_is_automatic_only_gate(task):
    target = replace(T, task_status=task)
    automatic, manual = preview(target), preview(target, manual=True)
    assert automatic['goal'].state == automatic['prompt'].state == 'passive'
    assert manual['goal'].ready and manual['prompt'].ready


def test_paused_goal_can_resume_manually():
    target = replace(T, goal_status='Paused', send_prompt=False)
    assert not recipient_readiness(target, AppConfig(), {}, '').ready
    assert recipient_readiness(target, AppConfig(), {}, '', manual=True).ready


@pytest.mark.parametrize('field', ['task_status', 'goal_status'])
@pytest.mark.parametrize('manual', [False, True])
def test_unreadable_status_requires_verification_for_both_actions(field, manual):
    actions = preview(replace(T, **{field: 'Unavailable'}), manual=manual)
    assert all(action.state == 'uncertain' and action.issue == field for action in actions.values())
    assert preview(replace(T, send_goal=False, **{field: 'Unavailable'}), manual=manual)['prompt'].state == 'uncertain'


@pytest.mark.parametrize('status', ['Error', 'systemError'])
def test_error_statuses_still_allow_recovery(status):
    assert all(a.ready for a in preview(replace(T, task_status=status, goal_status=status)).values())


@pytest.mark.parametrize('manual', [False, True])
@pytest.mark.parametrize('field,value', [('task_status','Not loaded'), ('task_status','notLoaded'),
                                      ('task_status','Future status'), ('task_status','unknown'),
                                      ('task_status',''), ('goal_status','Future status'), ('goal_status','')])
def test_unloaded_or_unrecognized_cached_status_requires_live_message_verification(field, value, manual):
    target = replace(T, send_goal=False, **{field: value})
    action = preview(target, manual=manual)['prompt']
    assert action.state == 'uncertain' and action.issue == field
    assert not target_health(target, recipient_readiness(target, AppConfig(), {}, 'Continue', manual=manual))


def test_new_nonempty_goal_status_can_be_recovered_but_message_needs_live_verification():
    actions = preview(replace(T, goal_status='Future status'))
    assert actions['goal'].ready and actions['prompt'].state == 'uncertain'


@pytest.mark.parametrize('manual', [False, True])
@pytest.mark.parametrize('provider,kind', [('codex','window'), ('claude','window'),
                                         ('claude','session'), ('muse','session'), ('gemini','session'),
                                         ('antigravity','session'), ('opencode','session')])
def test_session_and_window_messages_keep_provider_specific_readiness(tmp_path, provider, kind, manual):
    transcript = tmp_path / 'chat.json'
    transcript.write_text('{}')
    target = replace(T, provider=provider, kind=kind, endpoint=str(transcript), cwd=str(tmp_path), pid=10,
                     send_goal=False, task_status='Saved', goal_status='Unavailable')
    assert preview(target, manual=manual)['prompt'].ready


def test_goal_limit_does_not_withhold_message():
    actions = preview(replace(T, goal_status='No goal'), AppConfig(goal_limit=0))
    assert actions['goal'].state == 'blocked' and actions['goal'].issue == 'allowance'
    assert actions['prompt'].ready


def test_message_limit_does_not_withhold_a_resumable_goal():
    actions = preview(config=AppConfig(prompt_limit=0))
    assert actions['prompt'].state == 'blocked' and actions['goal'].ready
    assert all(a.state == 'blocked' for a in preview(config=AppConfig(), message=' ').values())
    assert preview(config=AppConfig(prompt_limit=0), message=' ')['goal'].ready


def test_active_goal_is_not_an_activation_but_message_remains_eligible():
    actions = preview(replace(T, goal_status='Active'))
    assert actions['goal'].state == 'passive' and actions['prompt'].ready
    assert not recipient_readiness(replace(T, goal_status='Active', send_prompt=False), AppConfig(), {}, '').ready


def test_uncertain_attempts_explain_consumed_allowance_without_inventing_a_gate():
    target = replace(T, send_goal=False)
    usage = {(T.key, 'prompt'): Usage(1, 1)}
    action = preview(target, AppConfig(prompt_limit=1), usage)['prompt']
    assert action.state == 'blocked' and 'unconfirmed' in action.warning
    action = preview(target, AppConfig(prompt_limit=2), usage)['prompt']
    assert action.ready and action.warning
    assert all(a.state == 'uncertain' for a in preview(ledger_error='Disk unreadable').values())


@pytest.mark.parametrize('target', [replace(T, endpoint=''),
                                   replace(T, kind='window'), replace(T, kind='other')])
def test_missing_or_invalid_routing_is_explained(target):
    assert all(a.state == 'blocked' and a.issue == 'routing' for a in preview(target).values())


def test_saved_unavailable_recipient_is_unverified_and_no_actions_are_passive():
    assert all(a.state == 'uncertain' for a in preview(replace(T, status='Unavailable — saved selection')).values())
    assert not recipient_readiness(replace(T, send_prompt=False, send_goal=False), AppConfig(), {}, '').ready


@pytest.mark.parametrize('manual', [False, True])
def test_stopped_by_quota_is_ready_to_resume_without_becoming_active(manual):
    target = replace(T, goal_status='Stopped by quota', send_prompt=False)
    readiness = preview(target, manual=manual)
    assert readiness['goal'].ready
    assert target.goal_status == 'Stopped by quota'


def test_goal_profile_mismatch_only_blocks_goal():
    actions = preview(replace(T, endpoint='/wrong/ipc.sock'))
    assert actions['goal'].state == 'blocked' and actions['goal'].issue == 'routing'
    assert actions['prompt'].ready


@pytest.mark.parametrize("manual", [False, True])
def test_desktop_transport_failure_blocks_goal_and_message_independently(manual):
    target = replace(T, desktop_available=False, routing_error="Codex desktop is not reachable. Open selected row, then refresh.")
    actions = preview(target, config=AppConfig(launch_codex_desktop=False), manual=manual)
    assert set(actions) == {"goal", "prompt"}
    assert all(a.state == "blocked" and a.issue == "desktop" and "not reachable" in a.reason for a in actions.values())
    assert not target_health(target, recipient_readiness(target, AppConfig(), {}, "Continue", manual=manual))



def test_missing_desktop_previews_optional_startup_without_claiming_ready(tmp_path):
    target = replace(T, instance=str(tmp_path), desktop_available=False)
    actions = preview(target)
    assert all(a.state == 'uncertain' and a.issue == 'desktop_start' for a in actions.values())
    assert all('automatic launch' in a.reason for a in actions.values())


@pytest.mark.parametrize('field', ['task_status', 'goal_status'])
@pytest.mark.parametrize('manual', [False, True])
def test_unreadable_message_status_explains_recharge_will_verify(field, manual):
    action = preview(replace(T, send_goal=False, **{field: 'Future status'}), manual=manual)['prompt']
    assert action.state == 'uncertain' and action.issue == field
    assert 'Recharge will load and verify live task and Goal state before deciding' in action.reason
