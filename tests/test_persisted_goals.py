"""Read-only Goal recovery when the desktop has removed its shared daemon."""
import sqlite3
import sys

import pytest
from recharge_ai_task import goal_control
from recharge_ai_task.codex_ipc import DeliveryUncertain
from recharge_ai_task.goal_control import NativeGoals

pytestmark = pytest.mark.skipif(not sys.platform.startswith('linux'), reason='Linux native Goal recovery')


@pytest.fixture
def persisted_goal(tmp_path, monkeypatch):
    monkeypatch.setattr(goal_control, 'daemon_socket_directory', lambda: tmp_path / 'no-daemon')
    database = tmp_path / 'goals_1.sqlite'
    with sqlite3.connect(database) as db:
        db.execute('CREATE TABLE thread_goals (thread_id TEXT PRIMARY KEY,goal_id TEXT,objective TEXT,status TEXT,token_budget INTEGER,tokens_used INTEGER,time_used_seconds INTEGER,created_at_ms INTEGER,updated_at_ms INTEGER)')
        db.execute('INSERT INTO thread_goals VALUES (?,?,?,?,?,?,?,?,?)',
                   ('chosen', 'original-goal', 'Original objective', 'usage_limited', 200, 75, 123, 1123, 2456))
    return tmp_path, database


def change(database, **values):
    with sqlite3.connect(database) as db:
        db.execute('UPDATE thread_goals SET ' + ','.join(key + '=?' for key in values), list(values.values()))


def test_missing_daemon_reads_exact_existing_goal_without_writes(persisted_goal):
    home, database = persisted_goal
    before = database.read_bytes()
    with NativeGoals(str(home)) as goals:
        assert goals.get('chosen') == dict(threadId='chosen', goalId='original-goal', objective='Original objective',
            status='usageLimited', tokenBudget=200, tokensUsed=75, timeUsedSeconds=123,
            createdAt=1, createdAtMs=1123, updatedAt=2)
        assert goals.get('other') is None
        with pytest.raises(RuntimeError, match='read-only'):
            goals.server.call('thread/goal/set', {'threadId': 'chosen', 'status': 'active'})
    assert database.read_bytes() == before


def test_resume_uses_native_action_then_rechecks_persisted_state(persisted_goal):
    home, database = persisted_goal
    with NativeGoals(str(home)) as goals:
        expected = goals.get('chosen')
        assert goals.resume('chosen', expected,
            activate=lambda: change(database, status='active', tokens_used=76, time_used_seconds=124))
        after = goals.get('chosen')
    assert all(after[k] == expected[k] for k in goal_control.GOAL_IDENTITY_FIELDS)
    assert after['status'] == 'active' and after['tokensUsed'] == 76


@pytest.mark.parametrize('mutation', [dict(status='paused'), dict(status='complete'),
    dict(status='budget_limited'), dict(objective='Replacement'), dict(goal_id='replacement'),
    dict(created_at_ms=1124), dict(token_budget=999)])
def test_goal_changes_before_activation_are_protected(persisted_goal, mutation):
    home, database = persisted_goal
    with NativeGoals(str(home)) as goals:
        expected = goals.get('chosen')
        change(database, **mutation)
        assert goals.resume('chosen', expected, activate=lambda: pytest.fail('Activated changed/protected Goal')) is False


@pytest.mark.parametrize('mutation', [dict(goal_id='replacement'), dict(created_at_ms=1124),
    dict(token_budget=999), dict(tokens_used=0), dict(time_used_seconds=0), dict(status='paused')])
def test_unconfirmed_native_activation_is_uncertain(persisted_goal, mutation):
    home, database = persisted_goal
    with NativeGoals(str(home)) as goals:
        expected = goals.get('chosen')
        def activate():
            change(database, **dict(status='active', **{k:v for k,v in mutation.items() if k != 'status'}))
            if 'status' in mutation:
                change(database, status=mutation['status'])
        with pytest.raises(DeliveryUncertain):
            goals.resume('chosen', expected, activate=activate)


@pytest.mark.parametrize('mutation', [dict(tokens_used=-1), dict(time_used_seconds='invalid'),
    dict(token_budget=-1), dict(created_at_ms=-1), dict(goal_id=''), dict(objective='')])
def test_malformed_persisted_goal_fails_closed(persisted_goal, mutation):
    home, database = persisted_goal
    change(database, **mutation)
    with NativeGoals(str(home)) as goals:
        with pytest.raises(ValueError):
            goals.get('chosen')


def test_newest_unknown_schema_never_uses_older_goal_data(persisted_goal):
    home, _ = persisted_goal
    with sqlite3.connect(home / 'goals_2.sqlite') as db:
        db.execute('CREATE TABLE thread_goals (thread_id TEXT)')
    with pytest.raises(RuntimeError, match='schema is incompatible'):
        with NativeGoals(str(home)):
            pytest.fail('Used outdated Goal database')


def test_missing_goal_database_is_not_created(tmp_path, monkeypatch):
    monkeypatch.setattr(goal_control, 'daemon_socket_directory', lambda: tmp_path / 'no-daemon')
    with pytest.raises(RuntimeError, match='Goal data is unavailable'):
        with NativeGoals(str(tmp_path)):
            pytest.fail('Missing Goal schema treated as no Goal')
    assert not list(tmp_path.iterdir())


def test_creation_operations_still_require_a_daemon(persisted_goal):
    home, _ = persisted_goal
    with pytest.raises(RuntimeError, match='creation or queue operation'):
        with NativeGoals(str(home), experimental=True):
            pytest.fail('Read-only data used for creation')
