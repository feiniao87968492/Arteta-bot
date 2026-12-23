import os

from .http_client import get_shared_async_client
from .openai_compatible import OpenAICompatibleProvider
from ..registry import build_openai_tools
from plugins.arteta_model_gateway import DEFAULT_MAGPIE_URL, MAGPIE_MODEL


DEFAULT_CHAT_API_URL = DEFAULT_MAGPIE_URL + "/chat/completions"


def _env_int(name: str, default: int) -> int:
    try:
        return int(str(os.environ.get(name, default)).strip())
    except (TypeError, ValueError):
        return default


async def call_llm_with_tools(
    messages,
    model: str,
    api_key: str,
    api_url: str = DEFAULT_CHAT_API_URL,
    allowed_permissions=None,
    disabled_tools=None,
    temperature: float = 1.15,
    request_timeout: float = 80.0,
    tool_context=None,
):
    tools = build_openai_tools(
        include_permissions=allowed_permissions,
        exclude_names=set(disabled_tools or []),
        tool_context=tool_context,
    )
    provider = OpenAICompatibleProvider(
        client=get_shared_async_client(),
        api_url=api_url or DEFAULT_CHAT_API_URL,
        max_retries=_env_int("ARTETA_LLM_PROVIDER_MAX_RETRIES", 1),
    )
    return await provider.chat(
        messages=messages,
        model=model,
        api_key=api_key,
        tools=tools,
        temperature=temperature,
        timeout=float(request_timeout or 80.0),
        retry_reasoning_effort="none" if model == MAGPIE_MODEL else None,
    )
