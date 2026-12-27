"""Per-(mode, provider, profile) checkpoint isolation and legacy migration tests."""
import json
import stat

from recharge_ai_task import watch, watch_state
from recharge_ai_task.config import AppConfig
from recharge_ai_task.quota import normalize_profile_path
from recharge_ai_task.targets import Target


def test_codex_checkpoint_survives_adding_and_removing_other_providers(tmp_path, monkeypatch):
    codex_dir = tmp_path / "codex-a"
    claude_dir = tmp_path / "claude"
    gemini_dir = tmp_path / "gemini"
    codex_dir.mkdir()
    claude_dir.mkdir()
    gemini_dir.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_dir))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    monkeypatch.setenv("GEMINI_CLI_HOME", str(gemini_dir))

    codex_target = Target("thread", "c1", "Codex Chat", provider="codex", instance=str(codex_dir))
    claude_target = Target("session", "cl1", "Claude Chat", provider="claude", instance=str(claude_dir))
    gemini_target = Target("session", "g1", "Gemini Chat", provider="gemini", instance=str(gemini_dir))

    cfg_codex = AppConfig(desktop_targets=[codex_target.to_dict()])
    initial = watch.WatchState(
        pending=True,
        delivered={codex_target.key},
        seen_resets={(300, 1111)},
        expected_reset_at=2222,
    )
    db_path = watch_state.recharge_db_path()
    watch_state.save(cfg_codex, initial)
    assert db_path.exists()
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
    assert watch_state.load_scope("codex", codex_dir, mode="desktop").expected_reset_at == 2222

    # Adding Claude preserves Codex's checkpoint intact and initializes Claude independently.
    cfg_two = AppConfig(desktop_targets=[codex_target.to_dict(), claude_target.to_dict()])
    restored_two = watch_state.load(cfg_two)
    codex_two = watch_state.from_dict(restored_two.provider_states["codex"])
    claude_two = watch_state.from_dict(restored_two.provider_states["claude"])
    assert codex_two.pending is True
    assert codex_two.delivered == {codex_target.key}
    assert codex_two.seen_resets == {(300, 1111)}
    assert codex_two.expected_reset_at == 2222
    assert claude_two.pending is False and claude_two.delivered == set()

    # Adding Gemini preserves Codex's checkpoint unchanged; removing Claude & Gemini reloads it directly.
    cfg_three = AppConfig(desktop_targets=[codex_target.to_dict(), claude_target.to_dict(), gemini_target.to_dict()])
    restored_three = watch_state.load(cfg_three)
    codex_three = watch_state.from_dict(restored_three.provider_states["codex"])
    assert codex_three.pending is True
    assert codex_three.delivered == {codex_target.key}
    assert codex_three.seen_resets == {(300, 1111)}
    assert codex_three.expected_reset_at == 2222

    restored_codex = watch_state.load(cfg_codex)
    assert restored_codex.pending is True
    assert restored_codex.delivered == {codex_target.key}
    assert restored_codex.seen_resets == {(300, 1111)}
    assert restored_codex.expected_reset_at == 2222


def test_codex_profile_a_checkpoint_survives_adding_codex_profile_b(tmp_path, monkeypatch):
    profile_a = tmp_path / "profile-a"
    profile_b = tmp_path / "profile-b"
    profile_a.mkdir()
    profile_b.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(profile_a))

    target_a = Target("thread", "chat-a", "A", provider="codex", instance=str(profile_a))
    target_b = Target("thread", "chat-b", "B", provider="codex", instance=str(profile_b))

    cfg_a = AppConfig(desktop_targets=[target_a.to_dict()])
    state_a = watch.WatchState(
        pending=True,
        delivered={target_a.key},
        seen_resets={(300, 5000)},
        expected_reset_at=6000,
    )
    watch_state.save(cfg_a, state_a)
    path_a = watch_state.scope_state_path("codex", profile_a, mode="desktop")
    path_b = watch_state.scope_state_path("codex", profile_b, mode="desktop")
    assert path_a != path_b
    assert watch_state.load_scope("codex", profile_a).delivered == {target_a.key}
    assert watch_state.load_scope("codex", profile_b).delivered == set()

    cfg_ab = AppConfig(desktop_targets=[target_a.to_dict(), target_b.to_dict()])
    restored = watch_state.load(cfg_ab)
    key_a = watch_state.codex_profile_worker_key(normalize_profile_path(profile_a))
    key_b = watch_state.codex_profile_worker_key(normalize_profile_path(profile_b))
    assert set(restored.provider_states) == {key_a, key_b}

    child_a = watch_state.from_dict(restored.provider_states[key_a])
    child_b = watch_state.from_dict(restored.provider_states[key_b])
    assert child_a.pending is True
    assert child_a.delivered == {target_a.key}
    assert child_a.seen_resets == {(300, 5000)}
    assert child_a.expected_reset_at == 6000
    assert child_b.pending is False and child_b.delivered == set()

    # Saving child B via WatchConfig updates only profile B's row and leaves profile A intact.
    child_b.seen_resets.add((10080, 9000))
    child_b_cfg = watch.WatchConfig(provider="codex", profile=str(profile_b), desktop_targets=(target_b,))
    before_a = watch_state.load_scope("codex", profile_a)
    watch_state.save(child_b_cfg, child_b)
    assert watch_state.load_scope("codex", profile_a).seen_resets == before_a.seen_resets
    assert watch_state.load_scope("codex", profile_a).expected_reset_at == before_a.expected_reset_at
    assert watch_state.load_scope("codex", profile_b).seen_resets == {(10080, 9000)}


def test_legacy_combined_checkpoint_migrates_to_per_scope_files(tmp_path, monkeypatch):
    codex_dir = tmp_path / "codex"
    claude_dir = tmp_path / "claude"
    codex_dir.mkdir()
    claude_dir.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_dir))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))

    codex_target = Target("thread", "c1", "Codex Chat", provider="codex", instance=str(codex_dir))
    claude_target = Target("session", "cl1", "Claude Chat", provider="claude", instance=str(claude_dir))
    cfg = AppConfig(desktop_targets=[codex_target.to_dict(), claude_target.to_dict()])

    codex_legacy = watch_state.to_dict(watch.WatchState(
        pending=True,
        delivered={codex_target.key},
        seen_resets={(300, 777)},
        expected_reset_at=888,
    ))
    claude_legacy = watch_state.to_dict(watch.WatchState(
        pending=False,
        delivered={claude_target.key},
        seen_resets={(10080, 999)},
    ))
    legacy_path = watch_state.legacy_state_path(cfg)
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(json.dumps({
        "provider_states": {"codex": codex_legacy, "claude": claude_legacy},
    }), encoding="utf-8")

    codex_scope_path = watch_state.scope_state_path("codex", codex_dir, mode="desktop")
    claude_scope_path = watch_state.scope_state_path("claude", claude_dir, mode="desktop")
    assert not codex_scope_path.exists() and not claude_scope_path.exists()

    restored = watch_state.load(cfg)
    assert watch_state.from_dict(restored.provider_states["codex"]).seen_resets == {(300, 777)}
    assert watch_state.from_dict(restored.provider_states["codex"]).delivered == {codex_target.key}
    assert watch_state.from_dict(restored.provider_states["claude"]).seen_resets == {(10080, 999)}
    assert watch_state.from_dict(restored.provider_states["claude"]).delivered == {claude_target.key}

    # Saving persists independent per-scope rows in private (0600) recharge.sqlite.
    watch_state.save(cfg, restored)
    db_path = watch_state.recharge_db_path()
    assert db_path.exists()
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
    assert legacy_path.exists()

    # Removing Claude still loads Codex directly from its own per-scope row.
    cfg_codex = AppConfig(desktop_targets=[codex_target.to_dict()])
    only_codex = watch_state.load(cfg_codex)
    assert only_codex.pending is True
    assert only_codex.delivered == {codex_target.key}
    assert only_codex.seen_resets == {(300, 777)}
    assert only_codex.expected_reset_at == 888


def test_goal_continuation_state_survives_watch_restart_roundtrip():
    target=Target('thread','chosen','Chat',instance='/profile',provider='codex')
    record=watch._goal_continuation_record('/profile',{'threadId':'chosen','goalId':'g'},100.0)
    original=watch.WatchState(
        completed_actions={target.key:['prompt']},
        goal_continuations={target.key:record},
    )
    restored=watch_state.from_dict(watch_state.to_dict(original))
    assert restored.completed_actions=={target.key:['prompt']}
    assert restored.goal_continuations=={target.key:record}
    assert [watch._goal_continuation_delay(i) for i in range(5)]==[5,10,20,30,30]
    assert watch._goal_continuation_delay(5) is None
    assert watch._next_goal_continuation_at(restored.goal_continuations)==105.0
    restored.goal_continuations[target.key].update(state='uncertain',attempts=5)
    assert watch._next_goal_continuation_at(restored.goal_continuations) is None


def test_new_quota_cycle_discards_only_terminal_goal_continuations():
    pending = watch._goal_continuation_record('/profile', {'goalId': 'g'}, 100)
    terminal = dict(pending, state='expired')
    state = watch.WatchState(goal_continuations={'pending': pending, 'terminal': terminal})
    watch._retain_pending_goal_continuations(state)
    assert state.goal_continuations == {'pending': pending}
