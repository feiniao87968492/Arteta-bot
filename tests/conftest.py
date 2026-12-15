import os
import tempfile
from pathlib import Path

import pytest
from hypothesis import settings


settings.register_profile("ci", max_examples=200, stateful_step_count=100, deadline=None)
settings.register_profile("deep", max_examples=2000, stateful_step_count=100, deadline=None)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci"))


def pytest_configure(config):
    parent = Path(__file__).resolve().parents[1] / "artifacts" / "pytest"
    parent.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="run-", dir=str(parent)))
    paths = {
        "ARTETA_DB_PATH": root / "arsenal.db",
        "ARTETA_CHROMA_DIR": root / "chroma",
        "ARTETA_SWEARS_FILE": root / "swears.json",
        "ARTETA_AGENT_BEHAVIOR_POLICY_PATH": root / "policy.json",
        "ARTETA_AGENT_UI_PREFS_PATH": root / "ui.json",
        "ARTETA_AGENT_TOOL_POLICY_PATH": root / "tools.json",
        "ARTETA_PARTICIPATION_LOCK_PATH": root / "participation.lock",
    }
    config._arteta_test_environment = {key: os.environ.get(key) for key in paths}
    for key, path in paths.items():
        os.environ[key] = str(path)


def pytest_unconfigure(config):
    for key, value in config._arteta_test_environment.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


@pytest.fixture(autouse=True)
def isolated_behavior_policies(tmp_path, monkeypatch):
    for key, filename in (
        ("ARTETA_AGENT_BEHAVIOR_POLICY_PATH", "policy.json"),
        ("ARTETA_AGENT_UI_PREFS_PATH", "ui.json"),
        ("ARTETA_AGENT_TOOL_POLICY_PATH", "tools.json"),
        ("ARTETA_PARTICIPATION_LOCK_PATH", "participation.lock"),
    ):
        monkeypatch.setenv(key, str(tmp_path / filename))
    monkeypatch.delenv("ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH", raising=False)
