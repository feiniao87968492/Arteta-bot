import ast
from pathlib import Path

import pytest
from hypothesis import given, strategies as st

from plugins.arteta_model_gateway import get_model_gateway


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:3425", "http://127.0.0.1:3425/v1/",
    "http://127.0.0.1:3425/v1/chat/completions",
])
def test_gateway_normalizes_openai_endpoint(url):
    gateway = get_model_gateway({"ARTETA_MAGPIE_URL": url, "ARTETA_MAGPIE_API_KEY": ""})
    assert gateway.chat_url == "http://127.0.0.1:3425/v1/chat/completions"
    assert gateway.api_key == "magpie-artetabot"
    assert gateway.model == "group/artetabot"


@pytest.mark.parametrize("url", ["file:///tmp/key", "http://user:secret@localhost:3425", "https://gateway.example?key=secret"])
def test_gateway_rejects_invalid_or_credential_bearing_urls(url):
    with pytest.raises(ValueError):
        get_model_gateway({"ARTETA_MAGPIE_URL": url})


def test_remote_gateway_requires_its_own_key_and_hides_it_from_repr():
    with pytest.raises(ValueError, match="ARTETA_MAGPIE_API_KEY"):
        get_model_gateway({"ARTETA_MAGPIE_URL": "https://magpie.example", "ARTETA_MAGPIE_API_KEY": ""})
    gateway = get_model_gateway({"ARTETA_MAGPIE_URL": "https://magpie.example", "ARTETA_MAGPIE_API_KEY": "remote-secret"})
    assert gateway.api_key == "remote-secret"
    assert "remote-secret" not in repr(gateway)


@given(secret=st.text(max_size=100), model=st.text(max_size=100))
def test_legacy_vendor_settings_cannot_override_the_shared_route(secret, model):
    values = {
        prefix + suffix: value for prefix in ("DEEPSEEK", "ALGO", "VISION", "GROK", "IMAGE")
        for suffix, value in (("_API_KEY", secret), ("_MODEL", model), ("_API_URL", "https://old.example"))
    }
    values.update({"ARTETA_MAGPIE_URL": "http://127.0.0.1:3425", "ARTETA_MAGPIE_API_KEY": ""})
    gateway = get_model_gateway(values)
    assert gateway.model == "group/artetabot"
    assert gateway.api_key == "magpie-artetabot"
    assert gateway.chat_url == "http://127.0.0.1:3425/v1/chat/completions"


def test_all_bot_model_entrypoints_read_shared_gateway_instead_of_vendor_settings():
    root = Path(__file__).resolve().parents[1]
    for filename in ("arteta_chat.py", "arteta_daily.py", "arteta_weekly.py", "arteta_tools.py"):
        tree = ast.parse((root / "plugins" / filename).read_text(encoding="utf-8"))
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
        assert any(isinstance(node.func, ast.Name) and node.func.id == "get_model_gateway" for node in calls)
        for node in calls:
            if isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args:
                key = node.args[0]
                if isinstance(key, ast.Constant):
                    assert key.value not in {
                        "deepseek_api_key", "deepseek_api_url", "deepseek_model",
                        "algo_api_key", "algo_api_url", "algo_model",
                        "vision_api_key", "vision_api_url", "vision_model", "siliconflow_api_key",
                    }, filename
