from ..context import ToolContext
from ..registry import ToolSpec, ensure_tool


SCIENCE_SUBJECTS = ("general", "physics", "math", "algorithm", "code")


def _get_arteta_chat():
    from plugins import arteta_chat

    return arteta_chat


def _build_user_text(ctx: ToolContext, question: str) -> str:
    parts = [str(question or "").strip() or str(ctx.raw_message or "").strip()]
    if ctx.reply_text:
        parts.append("【引用消息】\n" + ctx.reply_text)
    if ctx.image_analysis:
        parts.append("【图片内容】\n" + ctx.image_analysis)
    return "\n\n".join(part for part in parts if part)


def _with_subject_context(user_text: str, subject: str, language: str) -> str:
    context = "题目类型：{0}".format(subject)
    if language:
        context += "\n编程语言：{0}".format(language)
    return "{0}\n\n{1}".format(context, user_text)


async def solve_science_question(
    ctx: ToolContext, question: str = "", subject: str = "general", language: str = ""
) -> str:
    if subject not in SCIENCE_SUBJECTS:
        raise ValueError("Unsupported science subject: {0}".format(subject))
    system_prompt = (
        "你是阿尔特塔式技术教练，负责解答数学、物理、算法和代码问题。"
        "请给出可执行推理，公式用 Markdown/LaTeX，代码用 fenced code block。"
    )
    user_text = _build_user_text(ctx, question)
    if not user_text:
        return "请提供要解答的题目。"
    completion = ctx.services.get("science_completion")
    if completion is None and ctx.capabilities is not None:
        return "[ToolError] Science completion service is unavailable."
    completion = completion or _get_arteta_chat().call_algo_llm
    return await completion(system_prompt, _with_subject_context(user_text, subject, language))


async def solve_algorithm_problem(ctx: ToolContext, question: str = "", language: str = "") -> str:
    return await solve_science_question(ctx, question=question, subject="algorithm", language=language)


def register_tools() -> None:
    base_schema = {
        "type": "object",
        "properties": {
            "question": {"type": "string", "description": "用户要解答的题目，默认使用原始消息"},
            "subject": {
                "type": "string",
                "enum": list(SCIENCE_SUBJECTS),
                "default": "general",
                "description": "题目类型；默认 general，物理 physics、数学 math、算法 algorithm、代码 code",
            },
            "language": {"type": "string", "description": "可选编程语言"},
        },
        "required": [],
    }
    ensure_tool(ToolSpec(
        name="solve_science_question",
        description="解答数学、物理、算法、代码等技术题，只返回答案文本，不直接发送 QQ 消息。",
        parameters=base_schema,
        handler=solve_science_question,
        permission="safe_write",
        category="science",
        timeout_seconds=100.0,
    ))
