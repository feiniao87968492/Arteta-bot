import inspect


MAX_REPLY_TEXT_BYTES = 1600


def iter_reply_text_chunks(text, max_bytes=MAX_REPLY_TEXT_BYTES):
    if max_bytes < 5:
        raise ValueError("text chunk budget must fit an escaped UTF-8 character")
    chunk = []
    chunk_bytes = 0
    for character in str(text or ""):
        escaped = {"&": "&amp;", "[": "&#91;", "]": "&#93;"}.get(character, character)
        character_bytes = len(escaped.encode("utf-8"))
        if chunk_bytes + character_bytes > max_bytes:
            yield "".join(chunk)
            chunk = []
            chunk_bytes = 0
        chunk.append(character)
        chunk_bytes += character_bytes
    if chunk:
        yield "".join(chunk)


async def send_reply_parts(send_image, send_text, image_bytes=None, continuation=None, can_send=None):
    async def allowed():
        if can_send is None:
            return True
        result = can_send()
        return bool(await result) if inspect.isawaitable(result) else bool(result)

    if image_bytes is not None:
        if not await allowed():
            return False
        await send_image(image_bytes)
    for chunk in iter_reply_text_chunks(continuation):
        if not await allowed():
            return False
        await send_text(chunk)
    return True


async def send_cream_reply(sender, text, can_send=None):
    from nonebot.adapters.onebot.v11 import MessageSegment
    from plugins.arteta_render import render_cream_reply

    image_bytes, continuation = await render_cream_reply(text)
    return await send_reply_parts(
        lambda image: sender(MessageSegment.image(image)),
        lambda chunk: sender(MessageSegment.text(chunk)),
        image_bytes, continuation, can_send=can_send,
    )


async def finish_cream_reply(matcher, text, can_send=None):
    await send_cream_reply(matcher.send, text, can_send=can_send)
    await matcher.finish()


async def send_render_text_artifacts(send_text, paths, ctx, send_allowed=None):
    from plugins.arteta_agent.response.artifacts import resolve_render_text_artifact

    for path in paths:
        resolved = resolve_render_text_artifact(ctx, path)
        if resolved is None:
            continue
        with resolved.open("r", encoding="utf-8", newline="") as source:
            while True:
                block = source.read(1600)
                if not block:
                    break
                if not await send_reply_parts(
                    None, send_text, continuation=block, can_send=send_allowed,
                ):
                    return False
    return True
