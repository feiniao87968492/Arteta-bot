import ast
import asyncio
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


ROOT = Path(__file__).resolve().parents[1]
COMMANDS_PATH = ROOT / "Docs/user/commands.md"
USER_DOCS = ("README.md", "Docs/user/features.md", "Docs/user/commands.md")


def registered_commands():
    commands = {}
    for path in (ROOT / "plugins").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "on_command":
                name = ast.literal_eval(node.args[0])
                aliases = next((ast.literal_eval(item.value) for item in node.keywords if item.arg == "aliases"), set())
                commands[name] = set(aliases)
    return commands


def command_rows():
    rows = {}
    for line in COMMANDS_PATH.read_text(encoding="utf-8").splitlines():
        cells = line.split("|")
        if len(cells) >= 5:
            name = re.fullmatch(r"\s*`([^`]+)`\s*", cells[1])
            if name:
                rows[name.group(1)] = cells[2:]
    return rows


def test_documented_commands_and_aliases_match_registered_implementation():
    implemented = registered_commands()
    rows = command_rows()
    assert set(rows) == set(implemented) | {"图生图", "发誓 /CLEAR"}
    for name, aliases in implemented.items():
        assert set(re.findall(r"`([^`]+)`", rows[name][0])) == aliases, name


def test_image_edit_is_a_message_prefix_instead_of_a_slash_command():
    tree = ast.parse((ROOT / "plugins/arteta_image.py").read_text(encoding="utf-8"))
    matcher = next(
        node.value for node in tree.body if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "img2img_cmd" for target in node.targets)
    )
    assert matcher.func.id == "on_message"
    rule = next(item.value for item in matcher.keywords if item.arg == "rule")
    assert rule.func.id == "startswith"
    assert ast.literal_eval(rule.args[0]) == "图生图"
    assert "不保证支持 `/图生图`" in COMMANDS_PATH.read_text(encoding="utf-8")


@pytest.mark.parametrize("relative", USER_DOCS)
def test_user_docs_distinguish_implemented_from_enabled_and_describe_current_reply(relative):
    text = (ROOT / relative).read_text(encoding="utf-8")
    assert "Cream HTML" in text and "Cream PIL" in text
    assert "确定性规则" in text
    assert "Magpie" in text and "group/artetabot" in text
    assert "ARTETA_USE_AGENT_REGISTRY" in text and "缺省" in text and "false" in text
    assert "当前群" in text and "所有群" in text
    assert "特权账号" in text and "群管理员" in text
    assert "IMAGE2_" not in text
    assert "短纯文本回复走 QQ 原生文本" not in text


@pytest.mark.parametrize("relative", USER_DOCS)
def test_user_document_links_resolve(relative):
    path = ROOT / relative
    links = re.findall(r"\[[^\]]+\]\(([^)]+)\)", path.read_text(encoding="utf-8"))
    for target in links:
        if not target.startswith(("http:", "https:", "#")):
            assert (path.parent / target.split("#")[0]).exists(), (relative, target)


def test_privileged_rows_do_not_grant_management_to_regular_group_admins():
    rows = command_rows()
    for name in (
        "下放", "clear", "今日总结", "周报", "刷新足球新闻", "足球情报同步状态",
        "同步足球情报", "重试足球索引", "重建足球新闻索引",
    ):
        assert "特权账号" in rows[name][1], name
    assert "任意群成员" in rows["塔闭嘴"][1]
    assert "任意群成员" in rows["塔说话"][1]
    assert "普通用户" in rows["刷新情报"][1]


def test_docs_disclose_confirmed_mention_and_reporting_boundaries():
    commands = COMMANDS_PATH.read_text(encoding="utf-8")
    features = (ROOT / "Docs/user/features.md").read_text(encoding="utf-8")
    assert "必须 @ 一位成员" in commands
    assert "多 bot 时可能重复" in commands
    assert "夏令时切换日可能错分边界消息" in commands
    assert "任务 10 跟进" in commands
    assert "夏令时切换日可能错分消息" in features


def weekly_function(name, namespace):
    path = ROOT / "plugins/arteta_weekly.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    function = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == name)
    function.decorator_list = []
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(path), "exec"), namespace)
    return namespace[name]


class FinishedHelpCheck(Exception):
    pass


def weekly_namespace():
    return {
        "Bot": object,
        "GroupMessageEvent": object,
        "ADMIN_QQ": "privileged",
        "weekly_cmd": SimpleNamespace(send=AsyncMock(), finish=AsyncMock(side_effect=FinishedHelpCheck)),
        "_generate_and_save": AsyncMock(return_value="report"),
        "publish_to_groups": AsyncMock(),
        "WEEKLY_NEWS_ENABLED": True,
        "is_bot_enabled": Mock(return_value=True),
        "logger": Mock(),
    }


@pytest.mark.parametrize("role", ["member", "admin", "owner"])
def test_manual_weekly_rejects_non_privileged_user_including_group_admin(role):
    namespace = weekly_namespace()
    event = SimpleNamespace(get_user_id=lambda: "ordinary", group_id=42, sender=SimpleNamespace(role=role))
    with pytest.raises(FinishedHelpCheck):
        asyncio.run(weekly_function("handle_weekly_manual", namespace)(object(), event))
    namespace["_generate_and_save"].assert_not_awaited()
    namespace["publish_to_groups"].assert_not_awaited()
    assert "只有教练组" in namespace["weekly_cmd"].finish.call_args.args[0]


def test_manual_weekly_publishes_only_to_current_group_even_with_schedule_disabled():
    namespace = weekly_namespace()
    namespace["WEEKLY_NEWS_ENABLED"] = False
    namespace["is_bot_enabled"].return_value = False
    event = SimpleNamespace(get_user_id=lambda: "privileged", group_id=42)
    with pytest.raises(FinishedHelpCheck):
        asyncio.run(weekly_function("handle_weekly_manual", namespace)(object(), event))
    namespace["publish_to_groups"].assert_awaited_once_with("report", group_ids=[42])


def test_manual_weekly_generation_failure_does_not_publish():
    namespace = weekly_namespace()
    namespace["_generate_and_save"].return_value = None
    event = SimpleNamespace(get_user_id=lambda: "privileged", group_id=42)
    with pytest.raises(FinishedHelpCheck):
        asyncio.run(weekly_function("handle_weekly_manual", namespace)(object(), event))
    namespace["publish_to_groups"].assert_not_awaited()
    assert "周报生成失败" in namespace["weekly_cmd"].finish.call_args.args[0]


@pytest.mark.parametrize("enabled,power", [(False, True), (True, False)])
def test_scheduled_weekly_respects_enablement_and_global_power(enabled, power):
    namespace = weekly_namespace()
    namespace["WEEKLY_NEWS_ENABLED"] = enabled
    namespace["is_bot_enabled"].return_value = power
    asyncio.run(weekly_function("weekly_news_job", namespace)())
    namespace["_generate_and_save"].assert_not_awaited()
    namespace["publish_to_groups"].assert_not_awaited()


def test_scheduled_weekly_uses_all_groups_publication():
    namespace = weekly_namespace()
    asyncio.run(weekly_function("weekly_news_job", namespace)())
    namespace["publish_to_groups"].assert_awaited_once_with("report")


def test_scheduled_weekly_generation_failure_does_not_publish():
    namespace = weekly_namespace()
    namespace["_generate_and_save"].return_value = None
    asyncio.run(weekly_function("weekly_news_job", namespace)())
    namespace["publish_to_groups"].assert_not_awaited()
