import os

import pytest

from dashboard.api.services.env_service import EnvService


def test_ops_configuration_reader_treats_missing_file_as_empty(tmp_path):
    service = EnvService(str(tmp_path / "missing.env"), ["DEEPSEEK_MODEL"], allow_linked=False)
    assert service.list_masked() == [{"name": "DEEPSEEK_MODEL", "exists": False, "masked": ""}]


def test_linked_configuration_reads_work_but_ops_inspection_rejects_links(tmp_path):
    actual = tmp_path / "actual.env"
    actual.write_text("DEEPSEEK_MODEL=linked-model\n", encoding="utf-8")
    linked = tmp_path / "configured.env"
    try:
        linked.symlink_to(actual)
    except OSError:
        pytest.skip("host cannot create file links")
    assert EnvService(str(linked), ["DEEPSEEK_MODEL"]).get("DEEPSEEK_MODEL") == "linked-model"
    with pytest.raises(ValueError):
        EnvService(str(linked), ["DEEPSEEK_MODEL"], allow_linked=False).read_text()
    assert actual.read_text(encoding="utf-8") == "DEEPSEEK_MODEL=linked-model\n"


def test_ops_configuration_reader_rejects_symlinked_parent(tmp_path):
    actual = tmp_path / "outside"
    actual.mkdir()
    (actual / "settings.env").write_text("DEEPSEEK_MODEL=linked-model\n", encoding="utf-8")
    linked = tmp_path / "linked"
    try:
        linked.symlink_to(actual, target_is_directory=True)
    except OSError:
        pytest.skip("host cannot create directory links")

    with pytest.raises((OSError, ValueError)):
        EnvService(str(linked / "settings.env"), ["DEEPSEEK_MODEL"], allow_linked=False).read_text()


@pytest.mark.skipif(os.name == "nt", reason="mount table validation is POSIX-specific")
def test_local_storage_check_resolves_symlinked_ancestor_before_mount_check(tmp_path, monkeypatch):
    from plugins.arteta_agent import developer_logs

    remote = tmp_path / "remote"
    remote.mkdir()
    linked = tmp_path / "linked"
    try:
        linked.symlink_to(remote, target_is_directory=True)
    except OSError:
        pytest.skip("host cannot create directory links")
    checked = []

    def mount_type(path, mountinfo):
        checked.append(os.path.realpath(path))
        return "nfs"

    monkeypatch.setattr(developer_logs, "_mount_type_for_path", mount_type)
    with pytest.raises(ValueError, match="local controlled"):
        developer_logs.require_local_controlled_path(linked / "settings.env")
    assert checked == [str(remote / "settings.env")]
import os
import pytest


def test_mask_and_update_whitelisted_key(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("DEEPSEEK_API_KEY=sk-abcdef123456\nOTHER=value\n", encoding="utf-8")
    service = EnvService(str(env_file), ["DEEPSEEK_API_KEY"])
    values = service.list_masked()
    assert values[0]["name"] == "DEEPSEEK_API_KEY"
    assert values[0]["exists"] is True
    assert values[0]["masked"].startswith("sk-")
    assert "abcdef" not in values[0]["masked"]

    service.update("DEEPSEEK_API_KEY", "sk-newvalue9999")
    text = env_file.read_text(encoding="utf-8")
    assert "DEEPSEEK_API_KEY=sk-newvalue9999" in text
    assert "OTHER=value" in text


def test_update_syncs_dashboard_runtime_environment(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("DEEPSEEK_MODEL=old-model\n", encoding="utf-8")
    monkeypatch.delenv("DEEPSEEK_MODEL", raising=False)
    service = EnvService(str(env_file), ["DEEPSEEK_MODEL"])

    service.update("DEEPSEEK_MODEL", "deepseek-v4-flash")

    assert service.get("DEEPSEEK_MODEL") == "deepseek-v4-flash"
    assert service.check_effective("DEEPSEEK_MODEL")["effective"] is True
    assert service.check_effective("DEEPSEEK_MODEL")["runtime_value"] == "deepseek-v4-flash"


def test_model_and_url_values_are_not_masked(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "ALGO_API_KEY=sk-secret123456\n"
        "ALGO_API_URL=https://www.boxying.com/v1/chat/completions\n"
        "ALGO_MODEL=gpt-5.5\n"
        "DEEPSEEK_MODEL=gpt-5.5\n"
        "IMAGE_BASE_URL=https://image.example.com/v1\n",
        encoding="utf-8",
    )
    service = EnvService(
        str(env_file),
        ["ALGO_API_KEY", "ALGO_API_URL", "ALGO_MODEL", "DEEPSEEK_MODEL", "IMAGE_BASE_URL"],
    )

    values = {item["name"]: item for item in service.list_masked()}

    assert values["ALGO_API_KEY"]["masked"] != "sk-secret123456"
    assert values["ALGO_API_URL"]["masked"] == "https://www.boxying.com/v1/chat/completions"
    assert values["ALGO_MODEL"]["masked"] == "gpt-5.5"
    assert values["DEEPSEEK_MODEL"]["masked"] == "gpt-5.5"
    assert values["IMAGE_BASE_URL"]["masked"] == "https://image.example.com/v1"


def test_atomic_group_replace_preserves_comments_and_unrelated_values(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# Provider configuration\n"
        "DEEPSEEK_MODEL=old-model # chat model\n"
        "OTHER=value\n",
        encoding="utf-8",
    )
    service = EnvService(str(env_file), [])

    service.replace_values_atomic({"DEEPSEEK_MODEL": "new-model", "DEEPSEEK_API_KEY": "sk-new"})

    assert env_file.read_text(encoding="utf-8") == (
        "# Provider configuration\n"
        "DEEPSEEK_MODEL=new-model # chat model\n"
        "OTHER=value\n"
        "DEEPSEEK_API_KEY=sk-new\n"
    )


def test_env_reader_rejects_oversized_files(tmp_path, monkeypatch):
    from dashboard.api.services import env_service

    env_file = tmp_path / ".env"
    env_file.write_text("KEY=value", encoding="utf-8")
    monkeypatch.setattr(env_service, "MAX_ENV_FILE_BYTES", 4)
    with pytest.raises(ValueError, match="size limit"):
        EnvService(str(env_file), ["KEY"]).list_masked()
    with pytest.raises(ValueError, match="size limit"):
        EnvService(str(env_file), ["KEY"]).update("KEY", "replacement")
    assert env_file.read_text(encoding="utf-8") == "KEY=value"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO is unavailable")
def test_env_reader_rejects_fifo_without_blocking(tmp_path):
    env_file = tmp_path / ".env"
    os.mkfifo(str(env_file))
    with pytest.raises(ValueError, match="regular file"):
        EnvService(str(env_file), ["KEY"]).list_masked()
