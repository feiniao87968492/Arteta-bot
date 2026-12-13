import asyncio
import inspect
from dataclasses import dataclass
from typing import Optional


MAX_REPLY_TEXT_BYTES = 1600


class ReplyRateLimited(RuntimeError):
    """An adapter's explicit confirmation that this send was rejected, not accepted."""


class ReplyRejected(RuntimeError):
    pass


@dataclass
class ReplyDeliveryResult:
    complete: bool = True
    images_sent: int = 0
    text_chars: int = 0
    error: Optional[Exception] = None
    recording_failures: int = 0

    def __bool__(self):
        return self.complete

    @property
    def any_sent(self):
        return bool(self.images_sent or self.text_chars)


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


async def send_reply_parts(
    send_image, send_text, image_bytes=None, continuation=None, can_send=None,
    on_text_sent=None, on_image_sent=None, sleep=None,
):
    result = ReplyDeliveryResult()

    async def allowed():
        if can_send is None:
            return True
        result = can_send()
        return bool(await result) if inspect.isawaitable(result) else bool(result)

    async def deliver(sender, payload):
        delays = (0.1, 0.3)
        for attempt in range(len(delays) + 1):
            if not await allowed():
                return False
            try:
                response = await sender(payload)
                if response is False or (
                    isinstance(response, dict) and (
                        response.get("status") == "failed"
                        or response.get("retcode", 0) not in (None, 0)
                    )
                ):
                    raise ReplyRejected("adapter explicitly rejected send")
                return True
            except ReplyRateLimited:
                if attempt == len(delays):
                    raise
                await (sleep or asyncio.sleep)(delays[attempt])

    async def record(callback, *args):
        if callback is not None:
            try:
                await callback(*args)
            except Exception:
                result.recording_failures += 1

    try:
        if image_bytes is not None:
            if not await deliver(send_image, image_bytes):
                result.complete = False
                return result
            result.images_sent += 1
            await record(on_image_sent)
        for chunk in iter_reply_text_chunks(continuation):
            if not await deliver(send_text, chunk):
                result.complete = False
                return result
            result.text_chars += len(chunk)
            await record(on_text_sent, chunk)
    except Exception as exc:
        result.complete = False
        result.error = exc
    return result


async def send_cream_reply(sender, text, can_send=None):
    from nonebot.adapters.onebot.v11 import MessageSegment
    from plugins.arteta_render import render_cream_reply

    try:
        image_bytes, continuation = await render_cream_reply(text)
    except Exception:
        image_bytes, continuation = None, text
    return await send_reply_parts(
        lambda image: sender(MessageSegment.image(image)),
        lambda chunk: sender(MessageSegment.text(chunk)),
        image_bytes, continuation, can_send=can_send,
    )


async def finish_cream_reply(matcher, text, can_send=None):
    await send_cream_reply(matcher.send, text, can_send=can_send)
    await matcher.finish()


async def send_render_text_artifacts(send_text, paths, ctx, send_allowed=None, on_text_sent=None):
    from plugins.arteta_agent.response.artifacts import resolve_render_text_artifact

    result = ReplyDeliveryResult()
    try:
        for path in paths:
            resolved = resolve_render_text_artifact(ctx, path)
            if resolved is None:
                continue
            with resolved.open("r", encoding="utf-8", newline="") as source:
                while True:
                    block = source.read(1600)
                    if not block:
                        break
                    delivered = await send_reply_parts(
                        None, send_text, continuation=block, can_send=send_allowed,
                        on_text_sent=on_text_sent,
                    )
                    result.text_chars += delivered.text_chars
                    result.recording_failures += delivered.recording_failures
                    if not delivered:
                        result.complete = False
                        result.error = delivered.error
                        return result
    except Exception as exc:
        result.complete = False
        result.error = exc
    return result
