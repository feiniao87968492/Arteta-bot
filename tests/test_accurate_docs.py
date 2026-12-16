import ast
import asyncio
import re
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from plugins.arteta_model_gateway import get_model_gateway


ROOT = Path(__file__).resolve().parents[1]
COMMANDS_PATH = ROOT / "Docs/user/commands.md"
USER_DOCS = ("README.md", "Docs/user/features.md", "Docs/user/commands.md")
LEGACY_MUTE_COMMANDS = {"塔闭嘴", "塔说话"}


def registered_commands():
    commands = {}
    for path in (ROOT / "plugins").glob("*.py"):
        commands.update(commands_from_module_ast(ast.parse(path.read_text(encoding="utf-8"))))
    return commands


def commands_from_module_ast(tree):
    commands = {}

    def register(*args, **kwargs):
        name = args[0]
        commands[name] = set(kwargs.get("aliases", set()))
        return object()

    for statement in tree.body:
        if not isinstance(statement, (ast.Assign, ast.AnnAssign, ast.Expr)):
            continue
        calls = [
            node for node in ast.walk(statement)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "on_command"
        ]
        if not calls:
            continue
        namespace = {"on_command": register}
        exec(compile(ast.Module(body=[statement], type_ignores=[]), "command-registration-test", "exec"), namespace)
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
    for name in set(implemented):
        assert set(re.findall(r"`([^`]+)`", rows[name][0])) == implemented[name], name


def test_command_registration_inside_uninvoked_function_is_not_registered():
    tree = ast.parse(
        'def declare_later():\n'
        '    on_command("hidden", aliases={"secret"})\n'
        'visible = on_command("visible", aliases={"shown"})\n'
    )
    assert commands_from_module_ast(tree) == {"visible": {"shown"}}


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
    expected = {
        "下放": "特权账号：@ 当前群成员禁言 10 分钟；已有本群评分记录时另扣 10 点信任度，机器人需群管理权限。",
        "clear": "特权账号且仅限群聊：清除当前群长期对话记忆；不删除成员档案、誓言、足球新闻。",
        "今日总结": "特权账号，群内：生成当前群当日总结；无消息或模型失败会提示。",
        "周报": "特权账号，群内：生成阿森纳周报，目标为**当前群**；当前会经每个连接的 bot 发送，同群多 bot 时可能重复。尝试更新共享知识库，写入失败仍可能报告成功。",
        "同步足球情报": "特权账号，群内：手动运行全局足球资料同步，返回同步结果，不群发。",
        "足球情报维护": "特权账号，群内：`status` 只读状态，`retry` 重试失败索引，`rebuild` 重建索引；保留 SQLite 原始数据。",
        "足球情报同步状态": "特权账号，群内：查看共享足球资料的同步状态。",
        "重试足球索引": "特权账号，群内：重试失败的新闻索引。",
        "重建足球新闻索引": "特权账号，群内：重建全局足球新闻索引；不是清除群对话记忆。",
    }
    for name, permission in expected.items():
        assert rows[name][1].strip() == permission, name
    assert "特权账号" in rows["同步足球情报"][1]


def test_docs_disclose_confirmed_daily_and_refresh_boundaries():
    commands = COMMANDS_PATH.read_text(encoding="utf-8")
    features = (ROOT / "Docs/user/features.md").read_text(encoding="utf-8")
    assert "固定 86400 秒划定日期" in commands
    assert "刷新情报" in command_rows()["同步足球情报"][0]
    assert "夏令时切换日可能错分消息" in features
    assert "全局资料同步" in features


def test_authorized_mute_controls_are_documented():
    help_text = (ROOT / "plugins/arteta_help.py").read_text(encoding="utf-8")
    commands = COMMANDS_PATH.read_text(encoding="utf-8")
    assert all(command in text for command in LEGACY_MUTE_COMMANDS for text in [help_text, commands])
    assert "仅机器人管理员或本群管理员/群主" in help_text
    assert "总电源关闭时仍可解禁" in commands


def test_docs_include_powershell_activation_and_score_precedence():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    features = (ROOT / "Docs/user/features.md").read_text(encoding="utf-8")
    assert r".\.venv\Scripts\Activate.ps1" in readme
    assert "两类规则同时命中时先匹配价值贡献，结果为 +2" in features


def test_docs_disclose_daily_duplicates_and_overlapping_weekly_write_risk():
    commands = COMMANDS_PATH.read_text(encoding="utf-8")
    features = (ROOT / "Docs/user/features.md").read_text(encoding="utf-8")
    assert "多 bot 定时日报同群也会重复" in commands
    assert "较早开始但较晚完成的生成可能覆盖较新的知识文件" in commands
    assert "定时日报同群也可能重复" in features
    assert "较早开始但较晚结束的报告覆盖较新知识文件" in features


def test_docs_disclose_confirmed_mention_and_reporting_boundaries():
    commands = COMMANDS_PATH.read_text(encoding="utf-8")
    features = (ROOT / "Docs/user/features.md").read_text(encoding="utf-8")
    assert "必须 @ 一位成员" in commands
    assert "多 bot 时可能重复" in commands
    assert "夏令时切换日可能错分边界消息" in commands
    assert "任务 10 跟进" in commands
    assert "夏令时切换日可能错分消息" in features


@pytest.mark.parametrize("configured,expected", [(None, True), ("false", False), ("true", True)])
def test_daily_summary_setting_controls_runtime_gate(configured, expected):
    path = ROOT / "plugins/arteta_daily.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    assignment = next(
        node for node in tree.body if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "SUMMARY_ENABLED" for target in node.targets)
    )
    namespace = {"config": {} if configured is None else {"daily_summary_enabled": configured}}
    exec(compile(ast.Module(body=[assignment], type_ignores=[]), str(path), "exec"), namespace)
    assert namespace["SUMMARY_ENABLED"] is expected


def test_disabled_daily_summary_exits_before_services():
    path = ROOT / "plugins/arteta_daily.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    job = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "daily_summary_job")
    job.decorator_list = []
    power = Mock(side_effect=AssertionError("disabled job reached the power check"))
    generate = AsyncMock(side_effect=AssertionError("disabled job reached the summary generator"))
    namespace = {"SUMMARY_ENABLED": False, "logger": Mock(), "is_bot_enabled": power, "generate_summary": generate}
    exec(compile(ast.Module(body=[job], type_ignores=[]), str(path), "exec"), namespace)

    asyncio.run(namespace["daily_summary_job"]())

    power.assert_not_called()
    generate.assert_not_called()


def test_enabled_daily_summary_checks_connected_bots():
    path = ROOT / "plugins/arteta_daily.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    job = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "daily_summary_job")
    job.decorator_list = []
    bots = Mock(return_value={})
    namespace = {"SUMMARY_ENABLED": True, "logger": Mock(), "is_bot_enabled": Mock(return_value=True),
                 "nonebot": SimpleNamespace(get_bots=bots)}
    exec(compile(ast.Module(body=[job], type_ignores=[]), str(path), "exec"), namespace)
    asyncio.run(namespace["daily_summary_job"]())
    bots.assert_called_once_with()


def weekly_function(name, namespace):
    path = ROOT / "plugins/arteta_weekly.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    function = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == name)
    function.decorator_list = []
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(path), "exec"), namespace)
    return namespace[name]


@pytest.mark.parametrize("module,function_name,payload,expected", [
    ("arteta_daily", "generate_summary", [("player", "hello", 0)], "summary"),
    ("arteta_weekly", "generate_weekly_report", [("title", "https://example.test")], "report"),
])
@pytest.mark.parametrize("remote", [False, True])
def test_reports_use_magpie_without_legacy_provider_credentials(monkeypatch, module, function_name, payload, expected, remote):
    for name in ("DEEPSEEK_API_KEY", "DEEPSEEK_API_URL", "DEEPSEEK_MODEL", "ARTETA_MAGPIE_URL", "ARTETA_MAGPIE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    config = {
        "arteta_magpie_url": "https://gateway.example.test/v1" if remote else "http://127.0.0.1:3425/v1",
        "arteta_magpie_api_key": "test-gateway-key" if remote else "",
    }
    path = ROOT / "plugins" / (module + ".py")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = {"MODEL_GATEWAY", "DEEPSEEK_API_KEY", "DEEPSEEK_API_URL", "DEEPSEEK_MODEL"}
    statements = [
        node for node in tree.body if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id in names for target in node.targets)
    ]
    response = SimpleNamespace(status_code=200, json=lambda: {"choices": [{"message": {"content": expected}}]})
    client = SimpleNamespace(post=AsyncMock(return_value=response))
    context = AsyncMock()
    context.__aenter__.return_value = client
    namespace = {
        "config": config, "get_model_gateway": get_model_gateway,
        "httpx": SimpleNamespace(AsyncClient=Mock(return_value=context)),
        "get_prompt": Mock(return_value="prompt"), "SUMMARY_PROMPT": "summary",
        "WEEKLY_PROMPT": "report", "datetime": __import__("datetime").datetime,
        "fetch_article_content": AsyncMock(return_value="article"),
        "_clean_color_tags": lambda text: text, "logger": Mock(),
        "asyncio": SimpleNamespace(sleep=AsyncMock()),
    }
    exec(compile(ast.Module(body=statements, type_ignores=[]), str(path), "exec"), namespace)
    function = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == function_name)
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(path), "exec"), namespace)
    generate = namespace[function_name]
    assert asyncio.run(generate(payload)) == expected
    request = client.post.await_args
    assert request.args == (config["arteta_magpie_url"] + "/chat/completions",)
    assert request.kwargs["headers"]["Authorization"] == "Bearer " + (config["arteta_magpie_api_key"] or "magpie-artetabot")
    assert request.kwargs["json"]["model"] == "group/artetabot"
    client.post.reset_mock()
    assert not asyncio.run(generate([]))
    client.post.assert_not_awaited()
    response.status_code = 401
    assert not asyncio.run(generate(payload))
    assert client.post.await_count == 2


def test_chat_scoring_uses_current_deterministic_pipeline_not_historical_helpers():
    tree = ast.parse((ROOT / "plugins/arteta_chat.py").read_text(encoding="utf-8"))
    function = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "process_chat")
    calls = {
        node.func.id: node for node in ast.walk(function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id in {
            "strip_legacy_favor_markers", "evaluate_favorability", "apply_favor_change",
            "extract_favor_marker", "check_keyword_penalty",
        }
    }
    assert set(calls) == {"strip_legacy_favor_markers", "evaluate_favorability", "apply_favor_change"}
    assert calls["strip_legacy_favor_markers"].lineno < calls["evaluate_favorability"].lineno < calls["apply_favor_change"].lineno
    assert [argument.id for argument in calls["evaluate_favorability"].args] == ["prompt", "answer"]
    assignments = {
        target.id: node for node in ast.walk(function)
        if isinstance(node, ast.Assign)
        for target in node.targets if isinstance(target, ast.Name)
    }
    assert isinstance(assignments["favor_decision"].value, ast.Call)
    assert isinstance(assignments["favor_decision"].value.func, ast.Name)
    assert assignments["favor_decision"].value.func.id == "evaluate_favorability"
    inc_assignment = next(
        node for node in ast.walk(function)
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Tuple) and any(isinstance(item, ast.Name) and item.id == "inc" for item in target.elts) for target in node.targets)
    )
    inc_value = next(item for item in inc_assignment.value.elts if isinstance(item, ast.Attribute))
    assert isinstance(inc_value.value, ast.Name) and inc_value.value.id == "favor_decision"
    assert inc_value.attr == "delta"
    apply_calls = [
        node for node in ast.walk(function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id == "apply_favor_change"
    ]
    assert any(any(isinstance(argument, ast.Name) and argument.id == "inc" for argument in call.args) for call in apply_calls)


def test_manual_weekly_handler_remains_registered_on_command_matcher():
    path = ROOT / "plugins/arteta_weekly.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    command_assignment = next(
        node for node in tree.body if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "weekly_cmd" for target in node.targets)
    )
    assert isinstance(command_assignment.value.func, ast.Name)
    assert command_assignment.value.func.id == "on_command"
    handler = next(
        node for node in tree.body if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "handle_weekly_manual"
    )
    assert any(
        isinstance(decorator, ast.Call)
        and isinstance(decorator.func, ast.Attribute)
        and isinstance(decorator.func.value, ast.Name)
        and decorator.func.value.id == "weekly_cmd"
        and decorator.func.attr == "handle"
        for decorator in handler.decorator_list
    )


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


def weekly_delivery_namespace(memberships, render_fails=False):
    deliveries = []
    bots = {}
    for bot_id, groups in memberships.items():
        async def call_api(action, bot_id=bot_id, groups=groups, **kwargs):
            if action == "get_group_list":
                return [{"group_id": group_id} for group_id in groups]
            assert action == "send_group_msg"
            deliveries.append((bot_id, kwargs["group_id"], kwargs["message"]))
        bots[bot_id] = SimpleNamespace(call_api=AsyncMock(side_effect=call_api))
    namespace = weekly_namespace()
    namespace.update({
        "nonebot": SimpleNamespace(get_bots=lambda: bots),
        "date": date,
        "text_to_tactical_board": Mock(
            return_value=b"weekly-image",
            side_effect=RuntimeError("renderer unavailable") if render_fails else None,
        ),
        "MessageSegment": SimpleNamespace(image=lambda payload: {"type": "image", "data": payload}),
    })
    namespace["publish_to_groups"] = weekly_function("publish_to_groups", namespace)
    return namespace, deliveries, bots


@pytest.mark.parametrize("manual", [True, False])
def test_single_bot_weekly_handler_delivers_real_publisher_targets(manual):
    namespace, deliveries, bots = weekly_delivery_namespace({"bot": [42, 99]})
    if manual:
        event = SimpleNamespace(get_user_id=lambda: "privileged", group_id=42)
        with pytest.raises(FinishedHelpCheck):
            asyncio.run(weekly_function("handle_weekly_manual", namespace)(bots["bot"], event))
    else:
        asyncio.run(weekly_function("weekly_news_job", namespace)())
    assert deliveries == [
        ("bot", group_id, {"type": "image", "data": b"weekly-image"})
        for group_id in ([42] if manual else [42, 99])
    ]


def test_manual_weekly_current_multibot_duplicate_limitation_owned_by_task10():
    namespace, deliveries, bots = weekly_delivery_namespace({"first": [42], "second": [42, 99]})
    event = SimpleNamespace(get_user_id=lambda: "privileged", group_id=42)
    with pytest.raises(FinishedHelpCheck):
        asyncio.run(weekly_function("handle_weekly_manual", namespace)(bots["first"], event))
    assert [(bot_id, group_id) for bot_id, group_id, message in deliveries] == [("first", 42), ("second", 42)]


def test_scheduled_weekly_current_target_overwrite_limitation_owned_by_task10():
    namespace, deliveries, bots = weekly_delivery_namespace({"first": [42, 99], "second": [99]})
    asyncio.run(weekly_function("weekly_news_job", namespace)())
    assert [(bot_id, group_id) for bot_id, group_id, message in deliveries] == [("first", 99), ("second", 99)]
    for bot in bots.values():
        assert bot.call_api.await_args_list[0].args == ("get_group_list",)


def test_weekly_publisher_render_failure_delivers_clean_text_to_target():
    namespace, deliveries, bots = weekly_delivery_namespace({"bot": [42, 99]}, render_fails=True)
    asyncio.run(namespace["publish_to_groups"]("report", group_ids=[42]))
    assert len(deliveries) == 1
    bot_id, group_id, message = deliveries[0]
    assert (bot_id, group_id) == ("bot", 42)
    assert isinstance(message, str) and message.endswith("report")
    assert not re.search(r"\[/?(?:red|blue)\]", message)


@pytest.mark.parametrize("report,memberships", [("", {"bot": [42]}), ("report", {})])
def test_weekly_publisher_empty_report_or_no_bots_sends_nothing(report, memberships):
    namespace, deliveries, bots = weekly_delivery_namespace(memberships)
    asyncio.run(namespace["publish_to_groups"](report, group_ids=[42]))
    assert deliveries == []
    namespace["text_to_tactical_board"].assert_not_called()
