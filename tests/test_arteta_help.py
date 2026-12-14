import ast
import asyncio
import importlib.util
import re
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock


HELP_MODULE_PATH = Path(__file__).resolve().parents[1] / "plugins" / "arteta_help.py"


def install_help_import_stubs():
    previous = {}

    def remember(name, module):
        previous[name] = sys.modules.get(name)
        sys.modules[name] = module

    nonebot = types.ModuleType("nonebot")

    class DummyMatcher(object):
        def handle(self):
            def decorator(func):
                return func
            return decorator

        async def finish(self, message=None):
            return message

    nonebot.on_command = lambda *args, **kwargs: DummyMatcher()
    remember("nonebot", nonebot)

    adapter = types.ModuleType("nonebot.adapters.onebot.v11")
    adapter.Bot = object
    adapter.MessageEvent = type("MessageEvent", (), {})
    adapter.MessageSegment = type(
        "MessageSegment",
        (),
        {"image": staticmethod(lambda payload: {"type": "image", "data": payload})},
    )
    remember("nonebot.adapters.onebot.v11", adapter)

    render_mod = types.ModuleType("plugins.arteta_render")
    render_mod.text_to_tactical_board = lambda *args, **kwargs: b""
    render_mod.html_to_image = lambda *args, **kwargs: b""
    render_mod.needs_html_render = lambda *args, **kwargs: False
    remember("plugins.arteta_render", render_mod)

    return previous



def restore_modules(previous):
    for name, module in previous.items():
        if module is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = module



def load_arteta_help_module():
    previous = install_help_import_stubs()
    try:
        spec = importlib.util.spec_from_file_location("arteta_help_for_test", HELP_MODULE_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module, previous
    except Exception:
        restore_modules(previous)
        raise


class BuildHelpTextTests(unittest.TestCase):
    def test_build_help_text_includes_clear_memory_admin_command(self):
        arteta_help, previous = load_arteta_help_module()
        try:
            text = arteta_help.build_help_text()

            self.assertIn(
                "clear/清除记忆/清空记忆：清空当前群的长期对话记忆（仅固定特权账号）。",
                text,
            )
        finally:
            restore_modules(previous)

    def test_help_lists_supported_commands_and_image_editing(self):
        arteta_help, previous = load_arteta_help_module()
        try:
            text = arteta_help.build_help_text()
            for path in HELP_MODULE_PATH.parent.glob("*.py"):
                for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "on_command":
                        command_name = ast.literal_eval(node.args[0])
                        if command_name in {"塔闭嘴", "塔说话"}:
                            continue
                        self.assertIn(command_name, text, str(path))
                        aliases = next(
                            (ast.literal_eval(keyword.value) for keyword in node.keywords if keyword.arg == "aliases"),
                            set(),
                        )
                        for alias in aliases:
                            self.assertTrue(
                                any(
                                    self._has_menu_token(line, command_name)
                                    and self._has_menu_token(line, alias)
                                    for line in text.splitlines()
                                ),
                                "{0}: {1} alias {2} must appear with its command".format(path, command_name, alias),
                            )
            self.assertIn("图生图 [修改要求]", text)
            self.assertIn("发誓 /CLEAR", text)
            for obsolete in ("画图-pro", "画图pro", "画图2", "IMAGE2_", "DEEPSEEK_API_KEY"):
                self.assertNotIn(obsolete, text)
        finally:
            restore_modules(previous)

    @staticmethod
    def _has_menu_token(line, token):
        return re.search(r"(?<![\w]){0}(?![\w])".format(re.escape(token)), line) is not None

    def test_alias_token_does_not_match_substring(self):
        self.assertFalse(self._has_menu_token("A/塔子/阿尔特塔 [内容]：算法 amath", "a"))
        self.assertTrue(self._has_menu_token("A/a/塔子/阿尔特塔 [内容]：", "a"))
        self.assertFalse(self._has_menu_token("help/menu：查看菜单", "a"))

    def test_help_explains_permissions_scope_and_enablement(self):
        arteta_help, previous = load_arteta_help_module()
        try:
            text = arteta_help.build_help_text()
            self.assertIn("仅固定特权账号，非任意群管理员", text)
            management = text.split("[blue]*--- 球队管理（仅固定特权账号，非任意群管理员）---*[/blue]\n")[1].split("\n\n")[0]
            self.assertEqual(management.splitlines(), [
                "下放/禁言/红牌 [@某人]：当前群禁言 10 分钟并扣 10 点信任度，机器人需群管理权限。",
                "clear/清除记忆/清空记忆：清空当前群的长期对话记忆（仅固定特权账号）。",
                "今日总结/日报/daily：手动生成当前群当日总结。",
                "周报/weekly/weeklynews：手动目标为当前群；多个 bot 同在该群时可能重复发布，并尝试更新共享知识库（写入失败仍可能提示成功）。",
                "刷新足球新闻/足球新闻刷新：更新全局足球资料，不群发新闻。",
                "足球情报同步状态（也可用 /足球情报同步状态）：查看同步状态。",
                "同步足球情报（也可用 /同步足球情报）：更新全局足球资料。",
                "重试足球索引（也可用 /重试足球索引）：重试失败索引。",
                "重建足球新闻索引（也可用 /重建足球新闻索引）：重建共享新闻索引。",
            ])
            self.assertIn("手动目标为当前群；多个 bot 同在该群时可能重复发布", text)
            self.assertIn("周报每周一 09:00 目标为机器人加入的所有群", text)
            self.assertIn("已实现不代表当前已启用", text)
            self.assertNotIn("塔闭嘴", text)
            self.assertNotIn("塔说话", text)
            self.assertIn("不更新后续聊天上下文或全局新闻索引", text)
            self.assertIn("Cream PIL", text)
            self.assertIn("确定性规则", text)
            self.assertIn("https://github.com/feiniao87968492/Arteta-bot/blob/main/Docs/user/commands.md", text)
            self.assertIn("weeklynews", text)
            self.assertIn("like_me", text)
            self.assertIn("写入失败仍可能提示成功", text)
            self.assertIn("多 bot 时可能漏发或重复", text)
        finally:
            restore_modules(previous)

    def test_public_help_sends_one_html_image_without_running_actions(self):
        self.assert_help_delivery(True, False, False, b"html", 1, 0)

    def test_help_uses_tactical_board_when_html_is_not_needed(self):
        self.assert_help_delivery(False, False, False, b"board", 0, 1)

    def test_help_falls_back_to_board_when_browser_fails(self):
        self.assert_help_delivery(True, True, False, b"board", 1, 1)

    def test_help_falls_back_to_text_when_both_renderers_fail(self):
        self.assert_help_delivery(True, True, True, None, 1, 1)

    def test_help_falls_back_to_text_when_board_alone_fails(self):
        self.assert_help_delivery(False, False, True, None, 0, 1)

    def assert_help_delivery(self, use_html, html_fails, board_fails, expected, html_calls, board_calls):
        arteta_help, previous = load_arteta_help_module()
        try:
            arteta_help.needs_html_render = Mock(return_value=use_html)
            html_error = "secret-browser-detail"
            arteta_help.html_to_image = AsyncMock(
                return_value=b"html",
                side_effect=RuntimeError(html_error) if html_fails else None,
            )
            board_error = "secret-render-detail"
            arteta_help.text_to_tactical_board = Mock(
                return_value=b"board",
                side_effect=RuntimeError(board_error) if board_fails else None,
            )
            arteta_help.help_cmd.finish = AsyncMock()
            arteta_help.logger = Mock()
            asyncio.run(arteta_help.handle_help(object(), object()))
            expected_message = (
                arteta_help._plain_help_text(arteta_help.build_help_text())
                if expected is None
                else {"type": "image", "data": expected}
            )
            arteta_help.help_cmd.finish.assert_awaited_once_with(
                expected_message,
            )
            sent_message = arteta_help.help_cmd.finish.await_args.args[0]
            if expected is None:
                self.assertIn("阿森纳", sent_message)
                self.assertIn("帮助", sent_message)
                self.assertIn("weeklynews", sent_message)
                self.assertNotRegex(sent_message, r"\[/?(?:red|blue)\]")
                self.assertNotIn("*", sent_message)
                self.assertGreaterEqual(arteta_help.logger.warning.call_count, 1)
            else:
                self.assertIsInstance(sent_message, dict)
                self.assertEqual(sent_message.get("type"), "image")
                self.assertIs(sent_message.get("data"), expected)
            self.assertEqual(arteta_help.html_to_image.await_count, html_calls)
            self.assertEqual(arteta_help.text_to_tactical_board.call_count, board_calls)
            if html_fails or board_fails:
                for warning_call in arteta_help.logger.warning.call_args_list:
                    self.assertIn("RuntimeError", repr(warning_call))
                    self.assertNotIn(board_error, repr(warning_call))
                    self.assertNotIn(html_error, repr(warning_call))
        finally:
            restore_modules(previous)


class ReferenceImageBehaviorTests(unittest.TestCase):
    def test_landscape_reference_keeps_edges_and_adds_white_top_bottom_bars(self):
        from PIL import Image
        import io

        image_path = Path(__file__).resolve().parents[1] / "plugins" / "arteta_image.py"
        tree = ast.parse(image_path.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "preprocess_reference_image"
        )
        namespace = {"Image": Image, "io": io}
        exec(compile(ast.Module(body=[function], type_ignores=[]), str(image_path), "exec"), namespace)
        source = Image.new("RGB", (4, 2), (240, 20, 10))
        payload = io.BytesIO()
        source.save(payload, format="PNG")

        result = Image.open(io.BytesIO(namespace["preprocess_reference_image"](payload.getvalue())))
        self.assertEqual(result.size, (1024, 1024))
        edge_pixel = result.getpixel((0, 512))
        self.assertGreater(edge_pixel[0], 200)
        self.assertLess(edge_pixel[1], 50)
        self.assertLess(edge_pixel[2], 50)
        self.assertEqual(result.getpixel((0, 0)), (255, 255, 255))


if __name__ == "__main__":
    unittest.main()
