import secrets

import pytest

from dashboard.api.config import ENV_WHITELIST, get_settings, validate_public_settings


def test_dashboard_settings_include_logs_web_dist_and_public(monkeypatch, tmp_path):
    logs_dir = tmp_path / "ecs_logs"
    web_dist = tmp_path / "dist"
    env_file = tmp_path / ".env"

    monkeypatch.setenv("DASHBOARD_LOGS_DIR", str(logs_dir))
    monkeypatch.setenv("DASHBOARD_WEB_DIST", str(web_dist))
    monkeypatch.setenv("DASHBOARD_ENV_FILE", str(env_file))
    monkeypatch.setenv("DASHBOARD_PUBLIC", "true")
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "strong-secret")

    settings = get_settings()

    assert settings.logs_dir == str(logs_dir)
    assert settings.web_dist == str(web_dist)
    assert settings.env_file == str(env_file)
    assert settings.public is True


def test_dashboard_config_whitelist_removes_independent_vision_credentials():
    assert "VISION_API_KEY" not in ENV_WHITELIST
    assert "VISION_API_URL" not in ENV_WHITELIST
    assert "VISION_MODEL" not in ENV_WHITELIST
    assert "VISION_TIMEOUT" in ENV_WHITELIST


def test_dashboard_config_uses_magpie_instead_of_vendor_fields():
    assert "DEEPSEEK_API_URL" not in ENV_WHITELIST
    assert "DEEPSEEK_MODEL" not in ENV_WHITELIST
    assert "DEEPSEEK_API_KEY" not in ENV_WHITELIST
    assert "ARTETA_MAGPIE_URL" in ENV_WHITELIST
    assert "ARTETA_MAGPIE_API_KEY" not in ENV_WHITELIST
    assert "DEEPSEEK_TEMPERATURE" in ENV_WHITELIST


def test_dashboard_config_whitelist_includes_groksearch_backend():
    assert "ARTETA_GROKSEARCH_API_URL" in ENV_WHITELIST
    assert "ARTETA_GROKSEARCH_API_KEY" in ENV_WHITELIST
    assert "ARTETA_GROKSEARCH_MODEL" not in ENV_WHITELIST
    assert "ARTETA_GROKSEARCH_TIMEOUT" in ENV_WHITELIST


def test_dashboard_config_whitelist_includes_x_fetch_bridge():
    assert "ARTETA_X_FETCH_API_URL" in ENV_WHITELIST
    assert "ARTETA_X_FETCH_API_KEY" in ENV_WHITELIST


def test_validate_public_settings_rejects_missing_secret(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PUBLIC", "true")
    monkeypatch.delenv("DASHBOARD_SECRET_KEY", raising=False)

    settings = get_settings()

    with pytest.raises(RuntimeError) as exc:
        validate_public_settings(settings)
    assert "DASHBOARD_SECRET_KEY" in str(exc.value)


def test_validate_public_settings_allows_local_dev_without_secret(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PUBLIC", "false")
    monkeypatch.delenv("DASHBOARD_SECRET_KEY", raising=False)

    settings = get_settings()

    validate_public_settings(settings)


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.5"])
@pytest.mark.parametrize("secret", ["", "short", "a" * 43, "changeme" * 6])
def test_nonloopback_bind_requires_strong_secret_even_without_public_flag(monkeypatch, host, secret):
    monkeypatch.setenv("DASHBOARD_HOST", host)
    monkeypatch.setenv("DASHBOARD_PUBLIC", "false")
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", secret)
    with pytest.raises(RuntimeError, match="DASHBOARD_SECRET_KEY"):
        validate_public_settings(get_settings())
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", secrets.token_urlsafe(32))
    validate_public_settings(get_settings())


def test_dashboard_settings_include_prompts_file(monkeypatch, tmp_path):
    prompts_file = tmp_path / "prompts.json"

    monkeypatch.setenv("ARTETA_PROMPTS_FILE", str(prompts_file))

    settings = get_settings()

    assert settings.prompts_file == str(prompts_file)
