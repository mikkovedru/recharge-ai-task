import pytest

@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ANTIGRAVITY_CLI_HOME", str(tmp_path / "antigravity-cli"))
    monkeypatch.setenv("ANTIGRAVITY_APP_HOME", str(tmp_path / "antigravity"))
    monkeypatch.setenv("ANTIGRAVITY_CONFIG_HOME", str(tmp_path / "antigravity-config"))
    monkeypatch.setenv("ANTIGRAVITY_DESKTOP_CONFIG_DIR", str(tmp_path / "antigravity-desktop"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
