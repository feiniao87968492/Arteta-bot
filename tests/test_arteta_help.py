import ast
import asyncio
import importlib.util
import re
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from test_accurate_docs import LEGACY_MUTE_COMMANDS, registered_commands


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
    render_mod.text_to_tactical_board = Mock(return_value=b"")
    render_mod.html_to_image = AsyncMock(return_value=b"")
    render_mod.needs_html_render = lambda *args, **kwargs: False
    remember("plugins.arteta_render", render_mod)

    delivery_mod = types.ModuleType("plugins.arteta_reply_delivery")
    delivery_mod.finish_cream_reply = AsyncMock()
    remember("plugins.arteta_reply_delivery", delivery_mod)

    mute_mod = types.ModuleType("plugins.arteta_mute")
    mute_mod.is_muted = Mock(return_value=False)
    remember("plugins.arteta_mute", mute_mod)
    power_mod = types.ModuleType("plugins.arteta_power")
    power_mod.is_bot_enabled = Mock(return_value=True)
    remember("plugins.arteta_power", power_mod)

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
            for command_name, aliases in registered_commands().items():
                if command_name in LEGACY_MUTE_COMMANDS:
                    continue
                self.assertTrue(any(self._has_menu_token(line, command_name) for line in text.splitlines()), command_name)
                for alias in aliases:
                    self.assertTrue(
                        any(
                            self._has_menu_token(line, command_name)
                            and self._has_menu_token(line, alias)
                            for line in text.splitlines()
                        ),
                        "{0} alias {1} must appear with its command".format(command_name, alias),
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
                "下放/禁言/红牌 [@某人]：当前群禁言 10 分钟；已有本群评分记录时另扣 10 点信任度，机器人需群管理权限。",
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
            self.assertIn("同步全局足球资料，仅固定特权账号", text)
            self.assertIn("Cream PIL", text)
            self.assertIn("确定性规则", text)
            self.assertIn("https://github.com/feiniao87968492/Arteta-bot/blob/main/Docs/user/commands.md", text)
            self.assertIn("weeklynews", text)
            self.assertIn("like_me", text)
            self.assertIn("写入失败仍可能提示成功", text)
            self.assertIn("多 bot 时可能漏发或重复", text)
        finally:
            restore_modules(previous)

    def test_public_help_uses_shared_renderer_with_send_time_permissions(self):
        arteta_help, previous = load_arteta_help_module()
        try:
            event = types.SimpleNamespace(group_id=123, get_user_id=lambda: "user")
            asyncio.run(arteta_help.handle_help(object(), event))
            delivery = arteta_help.finish_cream_reply
            delivery.assert_awaited_once()
            self.assertIs(delivery.await_args.args[0], arteta_help.help_cmd)
            self.assertEqual(delivery.await_args.args[1], arteta_help.build_help_text())
            self.assertEqual(delivery.await_args.kwargs["group_id"], 123)
            self.assertTrue(delivery.await_args.kwargs["can_send"]())
            arteta_help.is_bot_enabled.return_value = False
            self.assertFalse(delivery.await_args.kwargs["can_send"]())
            arteta_help.is_bot_enabled.return_value = True
            arteta_help.is_muted.return_value = True
            self.assertFalse(delivery.await_args.kwargs["can_send"]())
            sys.modules["plugins.arteta_render"].html_to_image.assert_not_called()
            sys.modules["plugins.arteta_render"].text_to_tactical_board.assert_not_called()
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
