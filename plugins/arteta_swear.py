import asyncio
import json
import logging
import os
from pathlib import Path
import tempfile
import threading
from datetime import datetime

from nonebot import on_command
from nonebot.params import CommandArg
from nonebot.adapters.onebot.v11 import Bot, MessageEvent, MessageSegment

from plugins import arteta_entertainment as entertainment


DATA_DIR = Path("data")
SWEARS_FILE = Path(os.environ.get("ARTETA_SWEARS_FILE", str(DATA_DIR / "arteta_swears.json")))
MAX_OATHS_PER_GROUP_USER = 100
_lock = threading.RLock()
logger = logging.getLogger(__name__)


def load_swears() -> dict:
    if not SWEARS_FILE.exists():
        return {}
    data = json.loads(SWEARS_FILE.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or any(not isinstance(items, list) for items in data.values()):
        raise ValueError("invalid oath archive; preserve original file")
    return data


def save_swears(data: dict):
    SWEARS_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=str(SWEARS_FILE.parent),
                                         prefix=".oaths-", suffix=".tmp", delete=False) as target:
            temporary_path = target.name
            json.dump(data, target, ensure_ascii=False, indent=4)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary_path, str(SWEARS_FILE))
        temporary_path = None
    finally:
        if temporary_path is not None:
            try:
                os.unlink(temporary_path)
            except OSError:
                pass


def _visible(item, group_id):
    if not isinstance(item, dict):
        return False
    item_group = item.get("group_id")
    return str("" if item_group is None else item_group) == str(group_id or "")


def export_swears(user_id, group_id=""):
    with _lock:
        records = [item for item in load_swears().get(str(user_id), []) if _visible(item, group_id)]
    return json.dumps(records, ensure_ascii=False, indent=2)


async def _reply(matcher, bot, event, text):
    for start in range(0, len(text), 200):
        await bot.send(event, MessageSegment.text(text[start:start + 200]))
    await matcher.finish()


swear_cmd = on_command("发誓", aliases={"我要发誓", "立帖为证", "备忘录"}, priority=5, block=True)
check_swear_cmd = on_command("我的誓言", aliases={"誓言记录", "查看备忘录", "查誓言"}, priority=5, block=True)
export_cmd = on_command("导出誓言", aliases={"誓言导出"}, priority=5, block=True)


@swear_cmd.handle()
async def handle_swear(bot: Bot, event: MessageEvent, args=CommandArg()):
    content = args.extract_plain_text().strip()
    user_id = str(event.get_user_id())
    group_id = str(getattr(event, "group_id", "") or "")
    if not content:
        await swear_cmd.finish("格式：发誓 [你的目标]；历史可用 我的誓言/导出誓言 查看。")
        return
    clearing = content.upper() == "/CLEAR"
    if not clearing and (not group_id or not await asyncio.get_running_loop().run_in_executor(
        None, entertainment.capability_enabled, group_id, "oaths",
    )):
        await swear_cmd.finish(entertainment.disabled_message("oaths"))
        return
    if not clearing and not entertainment.is_bot_enabled():
        await swear_cmd.finish("机器人电源已关闭，未记录新誓言。")
        return
    try:
        with _lock:
            archive = load_swears()
            existing = archive.get(user_id, [])
            if clearing:
                kept = [item for item in existing if not _visible(item, group_id)]
                if kept != existing:
                    archive[user_id] = kept
                    save_swears(archive)
                reply = "已清除你在本群的誓言。" if group_id else "已清除你的旧版个人誓言。"
            else:
                if sum(1 for item in existing if _visible(item, group_id)) >= MAX_OATHS_PER_GROUP_USER:
                    reply = "本群可见誓言已达100条；旧记录保留，请先履行承诺或导出后自行清理。"
                else:
                    existing.append({"time": datetime.now().strftime("%Y-%m-%d %H:%M"), "content": content, "group_id": group_id})
                    archive[user_id] = existing
                    save_swears(archive)
                    try:
                        entertainment.record_usage(group_id, "oaths")
                    except Exception:
                        logger.exception("[Entertainment] oath saved but usage counter failed")
                    reply = "很好，你的承诺已保存：{0}".format(content)
    except (OSError, ValueError):
        logger.exception("[Entertainment] oath archive operation failed; preserving archive")
        await swear_cmd.finish("誓言档案读取或保存失败，原文件已保留，未宣告写入成功。")
        return
    await _reply(swear_cmd, bot, event, reply)


@check_swear_cmd.handle()
async def handle_check_swear(bot: Bot, event: MessageEvent):
    try:
        records = json.loads(export_swears(event.get_user_id(), getattr(event, "group_id", "")))
        text = "\n\n".join("[{0}] {1}\n目标：{2}".format(index, item.get("time", ""), item.get("content", ""))
                           for index, item in enumerate(records, 1)) or "当前会话范围内暂无誓言。旧版个人誓言可私聊查看。"
    except (OSError, ValueError):
        await check_swear_cmd.finish("誓言档案暂不可读，原文件已保留。")
        return
    await _reply(check_swear_cmd, bot, event, text)


@export_cmd.handle()
async def handle_export_swear(bot: Bot, event: MessageEvent):
    try:
        text = export_swears(event.get_user_id(), getattr(event, "group_id", ""))
    except (OSError, ValueError):
        await export_cmd.finish("誓言档案暂不可读，原文件已保留。")
        return
    await _reply(export_cmd, bot, event, text)
