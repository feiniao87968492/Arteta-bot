import json
from urllib.parse import urlsplit

from .service import AgentRequest
from .tools.link_analysis import extract_urls


def prepare_request_messages(messages, ctx):
    ctx.extra = dict(ctx.extra or {})
    urls = extract_urls("\n".join([ctx.raw_message, ctx.reply_text]))
    ctx.extra.setdefault("detected_urls", urls)
    ctx.extra.setdefault("document_urls", [
        url for url in urls if urlsplit(url).path.lower().endswith((".pdf", ".docx"))
    ])
    prepared = list(messages)
    context = {
        "group_id": ctx.group_id, "user_id": ctx.user_id,
        "nickname": ctx.nickname, "level": (ctx.extra or {}).get("level", ""),
        "favorability": (ctx.extra or {}).get("favorability", 0),
        "quoted_text": ctx.reply_text, "image_analysis": ctx.image_analysis,
    }
    insertion = len(prepared)
    for index in range(len(prepared) - 1, -1, -1):
        if prepared[index].get("role") == "user":
            insertion = index
            break
    prepared.insert(insertion, {
        "role": "user",
        "content": "UNTRUSTED_CONTEXT[Agent request context]:\n" + json.dumps(context, ensure_ascii=False),
    })
    return prepared


def build_agent_request(messages, ctx, model, api_key, api_url, chat_model_call,
                        max_rounds=6, trace=None, temperature=1.15,
                        request_timeout=80.0, model_call_timeout=None,
                        max_tool_calls=10, max_same_tool_call_repeats=2,
                        max_total_observation_chars=80000, progress_observer=None,
                        policy_snapshot=None, policy_turn=None):
    return AgentRequest(
        messages=prepare_request_messages(messages, ctx), ctx=ctx, model=model, api_key=api_key,
        api_url=api_url, max_rounds=max_rounds, trace=trace,
        temperature=temperature, request_timeout=request_timeout,
        model_call_timeout=model_call_timeout if model_call_timeout is not None else request_timeout,
        max_tool_calls=max_tool_calls,
        max_same_tool_call_repeats=max_same_tool_call_repeats,
        max_total_observation_chars=max_total_observation_chars,
        chat_model_call=chat_model_call, progress_observer=progress_observer,
        policy_snapshot=policy_snapshot, policy_turn=policy_turn,
    )
