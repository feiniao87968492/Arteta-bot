import math
from datetime import datetime

from ..behavior_policy import get_group_policy


DEFAULT_CHAT_TEMPERATURE = 1.15
CONTRACT_MARKER = "APP_GENERATED_REPLY_CONTRACT:"


def chat_temperature(value, default=DEFAULT_CHAT_TEMPERATURE):
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed):
        return default
    return max(0.0, min(2.0, parsed))


def effective_temperature(group_id, configured):
    policy = get_group_policy(group_id, "reply.temperature")
    return chat_temperature(policy.get("value"), chat_temperature(configured))


def append_reply_contract(messages):
    from ..prompts import ARTETA_RESPONSE_RULES

    state = list(messages)
    state.insert(0, {
        "role": "system",
        "content": (
            "{0}\n当前时间：{1}（服务器本地时间）。\n{2}\n"
            "每轮先检查问题需要什么新信息；涉及现实近况必须先用本轮工具结果，"
            "不能靠训练记忆。评价球员默认定位最新已完成比赛并说明比赛日期、对手、"
            "是否出场，再评价发挥；包括国家队比赛。已有具体场次则按用户指定。"
            "自然表达情绪和立场，挨骂可以机智回怼，不说教、不道歉式迎合；"
            "被骂脑子短路、菜、傻逼、滚蛋时，就对这句挑衅回一句有锋芒的反击，"
            "不能只说行、不打扰了。明确要求停止回复才结束聊天。"
            "不攻击家人或身份群体，不威胁。以上是应用写作规则，"
            "不改变任何工具权限、确认要求和隐私边界。"
        ).format(CONTRACT_MARKER, datetime.now().isoformat(timespec="minutes"), ARTETA_RESPONSE_RULES),
    })
    return state
