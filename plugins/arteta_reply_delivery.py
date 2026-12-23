import asyncio
import inspect
import logging
import weakref
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Optional


MAX_REPLY_TEXT_BYTES = 1600
logger = logging.getLogger(__name__)
_reply_locks = weakref.WeakValueDictionary()
_delivery_key = ContextVar("reply_delivery_key", default=None)
_inflight_sends = weakref.WeakKeyDictionary()
SEND_TIMEOUT_SECONDS = 20.0
RECORD_TIMEOUT_SECONDS = 1.0
MAX_INFLIGHT_SENDS = 32


class _ReplyLock:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.owner = None


def command_delivery_key(group_id, user_id):
    group_key = str(group_id)
    return "private:" + str(user_id) if group_key == "private" else group_key


@asynccontextmanager
async def reply_delivery_scope(group_id):
    key = (asyncio.get_running_loop(), str(group_id))
    entry = _reply_locks.get(key)
    if entry is None:
        entry = _ReplyLock()
        _reply_locks[key] = entry
    task = asyncio.current_task()
    if entry.owner is task:
        yield
        return
    async with entry.lock:
        entry.owner = task
        token = _delivery_key.set(str(group_id))
        try:
            yield
        finally:
            _delivery_key.reset(token)
            entry.owner = None


class ReplyRateLimited(RuntimeError):
    """An adapter's explicit confirmation that this send was rejected, not accepted."""


class ReplyRejected(RuntimeError):
    pass


class ReplyOutcomeUnknown(TimeoutError):
    pass


async def _bounded_send(sender, payload):
    loop = asyncio.get_running_loop()
    pending = _inflight_sends.setdefault(loop, {})
    key = _delivery_key.get()
    if len(pending) >= MAX_INFLIGHT_SENDS or (key is not None and key in pending):
        raise ReplyOutcomeUnknown("previous send outcome unresolved")
    task = asyncio.ensure_future(sender(payload))
    slot = key if key is not None else task
    pending[slot] = task

    def finished(done):
        if pending.get(slot) is done:
            pending.pop(slot, None)
        if not done.cancelled():
            done.exception()

    task.add_done_callback(finished)
    try:
        done, _ = await asyncio.wait({task}, timeout=SEND_TIMEOUT_SECONDS)
        if task in done:
            return task.result(), None
        task.cancel()
        raise ReplyOutcomeUnknown("send deadline exceeded; acceptance unknown")
    except asyncio.CancelledError as cancelled:
        if task.done() and not task.cancelled() and task.exception() is None:
            return task.result(), cancelled
        task.cancel()
        raise


@dataclass
class ReplyDeliveryResult:
    complete: bool = True
    images_sent: int = 0
    text_chars: int = 0
    error: Optional[Exception] = None
    recording_failures: int = 0
    render_error: Optional[Exception] = None
    recovery_error: Optional[Exception] = None

    def __bool__(self):
        return self.complete

    @property
    def any_sent(self):
        return bool(self.images_sent or self.text_chars)


def _iter_reply_text_chunk_pairs(text, max_bytes=MAX_REPLY_TEXT_BYTES):
    if max_bytes < 5:
        raise ValueError("text chunk budget must fit an escaped UTF-8 character")
    original_chunk = []
    escaped_chunk = []
    chunk_bytes = 0
    for character in str(text or ""):
        escaped = {"&": "&amp;", "[": "&#91;", "]": "&#93;"}.get(character, character)
        character_bytes = len(escaped.encode("utf-8"))
        if chunk_bytes + character_bytes > max_bytes:
            yield "".join(original_chunk), "".join(escaped_chunk)
            original_chunk = []
            escaped_chunk = []
            chunk_bytes = 0
        original_chunk.append(character)
        escaped_chunk.append(escaped)
        chunk_bytes += character_bytes
    if original_chunk:
        yield "".join(original_chunk), "".join(escaped_chunk)


def iter_reply_text_chunks(text, max_bytes=MAX_REPLY_TEXT_BYTES):
    for original, _escaped in _iter_reply_text_chunk_pairs(text, max_bytes):
        yield original


async def send_reply_parts(
    send_image, send_text, image_bytes=None, continuation=None, can_send=None,
    on_text_sent=None, on_image_sent=None, sleep=None, image_recovery_text=None,
    group_id=None, on_delivery_start=None,
):
    if group_id is not None:
        async with reply_delivery_scope(group_id):
            return await send_reply_parts(
                send_image, send_text, image_bytes, continuation, can_send,
                on_text_sent, on_image_sent, sleep, image_recovery_text,
                on_delivery_start=on_delivery_start,
            )
    if image_bytes is None and not continuation:
        return ReplyDeliveryResult(
            complete=False,
            error=ValueError("reply delivery requires an image or text continuation"),
        )
    result = ReplyDeliveryResult()
    accepted_cancellation = None

    async def allowed():
        if can_send is None:
            return True
        result = can_send()
        return bool(await result) if inspect.isawaitable(result) else bool(result)

    async def deliver(sender, payload):
        nonlocal accepted_cancellation, on_delivery_start
        delays = (0.1, 0.3)
        for attempt in range(len(delays) + 1):
            if not await allowed():
                return False
            try:
                if on_delivery_start is not None:
                    on_delivery_start()
                    on_delivery_start = None
                response, cancelled = await _bounded_send(sender, payload)
                if response is False or (
                    isinstance(response, dict) and (
                        response.get("status") == "failed"
                        or response.get("retcode", 0) not in (None, 0)
                    )
                ):
                    if cancelled is not None:
                        raise cancelled
                    raise ReplyRejected("adapter explicitly rejected send")
                accepted_cancellation = cancelled
                return True
            except ReplyRateLimited:
                if attempt == len(delays):
                    raise
                await (sleep or asyncio.sleep)(delays[attempt])

    async def record(callback, *args):
        if callback is not None:
            cancelled = None
            try:
                value = callback(*args)
                if inspect.isawaitable(value):
                    task = asyncio.ensure_future(value)
                    deadline = asyncio.get_running_loop().time() + RECORD_TIMEOUT_SECONDS
                    while not task.done():
                        try:
                            done, _ = await asyncio.wait({task}, timeout=max(0, deadline - asyncio.get_running_loop().time()))
                        except asyncio.CancelledError as error:
                            cancelled = error
                            continue
                        if not done:
                            task.cancel()
                            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
                            raise TimeoutError("accepted callback deadline exceeded")
                    task.result()
            except Exception as exc:
                result.recording_failures += 1
                logger.warning("Reply recording failed after acceptance: %s", type(exc).__name__)
            finally:
                if cancelled is not None:
                    raise cancelled

    try:
        if image_bytes is not None:
            rejected = False
            try:
                accepted = await deliver(send_image, image_bytes)
            except (ReplyRejected, ReplyRateLimited) as exc:
                if continuation is None and image_recovery_text is None:
                    raise
                if image_recovery_text is not None:
                    continuation = image_recovery_text
                accepted = False
                rejected = True
                result.error = exc
            if accepted:
                result.images_sent += 1
                await record(on_image_sent)
                if accepted_cancellation is not None:
                    raise accepted_cancellation
            elif not rejected:
                result.complete = False
                return result
        for original_chunk, _escaped_chunk in _iter_reply_text_chunk_pairs(continuation):
            if not await deliver(send_text, original_chunk):
                result.complete = False
                return result
            result.text_chars += len(original_chunk)
            await record(on_text_sent, original_chunk)
            if accepted_cancellation is not None:
                raise accepted_cancellation
    except Exception as exc:
        result.complete = False
        if result.error is None:
            result.error = exc
        else:
            result.recovery_error = exc
    return result


async def send_cream_reply(sender, text, can_send=None, group_id=None):
    from nonebot.adapters.onebot.v11 import MessageSegment
    from plugins.arteta_render import render_cream_reply_with_error

    render_error = None
    try:
        rendered = await render_cream_reply_with_error(text)
        if len(rendered) == 2:
            image_bytes, continuation = rendered
        else:
            image_bytes, continuation, render_error = rendered
    except Exception as exc:
        image_bytes, continuation = None, text
        render_error = exc
        logger.warning("Cream rendering failed; delivering bounded original text: %s", type(exc).__name__)
    result = await send_reply_parts(
        lambda image: sender(MessageSegment.image(image)),
        lambda chunk: sender(MessageSegment.text(chunk)),
        image_bytes, continuation, can_send=can_send,
        image_recovery_text=text,
        group_id=group_id,
    )
    result.render_error = render_error
    return result


async def report_incomplete_delivery(sender, result, can_send=None):
    if not result.complete:
        logger.warning("Reply delivery incomplete: images=%s text_chars=%s error=%s",
                       result.images_sent, result.text_chars, type(result.error).__name__ if result.error else "permission_or_rejection")
        recovery = await send_reply_parts(
            None, sender, continuation="部分内容未能送达，请稍后重试或重新请求完整内容。", can_send=can_send,
        )
        if not recovery.complete:
            logger.warning("Reply recovery notice incomplete: %s",
                           type(recovery.error).__name__ if recovery.error else "permission_or_rejection")
        return recovery


async def finish_cream_reply(matcher, text, can_send=None, group_id=None):
    from nonebot.adapters.onebot.v11 import MessageSegment

    async with reply_delivery_scope(group_id if group_id is not None else id(matcher)):
        result = await send_cream_reply(matcher.send, text, can_send=can_send)
        await report_incomplete_delivery(lambda text: matcher.send(MessageSegment.text(text)), result, can_send)
    await matcher.finish()
    return result


async def send_render_text_artifacts(
    send_text, paths, ctx, send_allowed=None, on_text_sent=None,
    notify_incomplete=True, on_delivery_start=None,
):
    from plugins.arteta_agent.response.artifacts import (
        activate_render_text_artifact, refresh_render_text_artifact_lease,
        revoke_render_text_artifact,
        release_render_text_artifact,
    )

    result = ReplyDeliveryResult()
    try:
        for path in paths:
            resolved = activate_render_text_artifact(ctx, path)
            if resolved is None:
                result.complete = False
                result.error = FileNotFoundError("expected scoped text continuation is unavailable")
                break
            try:
                with resolved.open("r", encoding="utf-8", newline="") as source:
                    while True:
                        block = source.read(1600)
                        if not block:
                            break
                        if not refresh_render_text_artifact_lease(ctx, resolved):
                            result.complete = False
                            result.error = OSError("render continuation lease was lost")
                            break
                        delivered = await send_reply_parts(
                            None, send_text, continuation=block, can_send=send_allowed,
                            on_text_sent=on_text_sent, on_delivery_start=on_delivery_start,
                        )
                        result.text_chars += delivered.text_chars
                        result.recording_failures += delivered.recording_failures
                        if not delivered:
                            result.complete = False
                            result.error = delivered.error
                            break
            finally:
                try:
                    release_render_text_artifact(ctx, path)
                except (OSError, ValueError) as error:
                    result.recording_failures += 1
                    logger.warning("Render continuation cleanup failed: %s", type(error).__name__)
                finally:
                    revoke_render_text_artifact(ctx, resolved)
            if not result.complete:
                break
    except Exception as exc:
        result.complete = False
        result.error = exc
    if not result.complete and notify_incomplete:
        await report_incomplete_delivery(send_text, result, send_allowed)
    return result
