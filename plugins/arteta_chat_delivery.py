import asyncio
import logging
import time

from .arteta_reply_delivery import (
    ReplyDeliveryResult, ReplyRateLimited, ReplyRejected, reply_delivery_scope,
    report_incomplete_delivery, send_render_text_artifacts, send_reply_parts,
)


logger = logging.getLogger(__name__)


def _retire_continuations(ctx, paths, result):
    from plugins.arteta_agent.response.artifacts import (
        release_render_text_artifact, revoke_render_text_artifact,
    )

    for path in paths:
        try:
            release_render_text_artifact(ctx, path)
        except (OSError, ValueError) as error:
            result.recording_failures += 1
            logger.warning("Render continuation cleanup failed: %s", type(error).__name__)
        finally:
            revoke_render_text_artifact(ctx, path)


def conversation_delivery_key(ctx):
    if str(ctx.group_id) == "private":
        return "private:" + str(ctx.user_id)
    return str(ctx.group_id)


class AcceptedReplyReceipt:
    def __init__(self, ctx, answer, record_memory, record_history=None, log=None, memory_answer=None):
        self.group_id = ctx.group_id
        self.answer = answer
        self.memory_answer = answer if memory_answer is None else memory_answer
        self.record_memory = record_memory
        self.record_history = record_history
        self.log = log or logger.warning
        self.main_chars = 0
        self.parts = []
        self.timestamp = None
        self.result = ReplyDeliveryResult()
        if getattr(ctx, "extra", None) is None:
            ctx.extra = {}
        ctx.extra["reply_delivery_result"] = self.result

    def mark_delivery_started(self):
        if self.timestamp is None:
            self.timestamp = int(time.time())

    def include(self, delivery):
        if delivery is None:
            self.result.complete = False
            self.result.error = RuntimeError("delivery receipt unavailable")
            return
        self.result.complete = self.result.complete and bool(delivery)
        self.result.images_sent += delivery.images_sent
        self.result.text_chars += delivery.text_chars
        self.result.recording_failures += delivery.recording_failures
        self.result.error = self.result.error or delivery.error
        self.result.render_error = self.result.render_error or delivery.render_error
        self.result.recovery_error = self.result.recovery_error or delivery.recovery_error

    def record_text(self, text):
        if self.record_history is not None:
            self.parts.append(text)

    def record_main(self, text):
        accepted = text[:max(0, len(self.answer) - self.main_chars)]
        self.main_chars += len(accepted)
        if accepted:
            self.record_text(accepted)

    async def flush(self):
        memory_recording_allowed = self.record_history is None
        if self.parts:
            try:
                persisted = await self.record_history("".join(self.parts), self.timestamp)
                memory_recording_allowed = persisted is not None and persisted is not False
            except Exception as error:
                self.result.recording_failures += 1
                self.log("[RecentContext] accepted reply history write failed group={0}: {1}".format(self.group_id, type(error).__name__))
            finally:
                self.parts.clear()
        if memory_recording_allowed and self.main_chars:
            try:
                await self.record_memory(self.memory_answer[:self.main_chars])
            except Exception as error:
                self.result.recording_failures += 1
                self.log("[Memory] delivered reply storage failed group={0}: {1}".format(self.group_id, type(error).__name__))


async def deliver_chat_reply(
    ctx, context_answer, image_artifacts, text_artifacts, send_main,
    send_image, send_text, resolve_image, can_send, record_history, record_memory, log=None,
    visible_answer=None,
):
    async with reply_delivery_scope(conversation_delivery_key(ctx)):
        request_text_artifacts = list(dict.fromkeys(text_artifacts))
        receipt = AcceptedReplyReceipt(ctx, context_answer if visible_answer is None else visible_answer,
                                       record_memory, record_history, log, memory_answer=context_answer)
        try:
            decision = await send_main(receipt.record_main, receipt.mark_delivery_started)
            receipt.include(decision.delivery)
            recovered_continuation_paths = set()
            ambiguous_continuation_paths = set()
            for artifact in image_artifacts:
                resolved = resolve_image(artifact)
                if resolved is None:
                    receipt.result.complete = False
                    receipt.result.error = FileNotFoundError("image artifact unavailable")
                    break
                try:
                    from plugins.arteta_agent.response.artifacts import resolve_image_recovery

                    recovery = resolve_image_recovery(ctx, artifact)
                    delivered = await send_reply_parts(
                        send_image, send_text, resolved.read_bytes(), can_send=can_send,
                        image_recovery_text=recovery[0] if recovery is not None else None,
                        on_text_sent=receipt.record_text,
                        on_delivery_start=receipt.mark_delivery_started,
                    )
                    receipt.include(delivered)
                    if (
                        recovery is not None
                        and isinstance(delivered.error, (ReplyRejected, ReplyRateLimited))
                        and recovery[1] is not None
                    ):
                        recovered_continuation_paths.add(recovery[1])
                    elif (
                        recovery is not None
                        and recovery[1] is not None
                        and not delivered
                    ):
                        ambiguous_continuation_paths.add(recovery[1])
                    if not delivered:
                        break
                except Exception as error:
                    receipt.result.complete = False
                    receipt.result.error = error
                    break
            if recovered_continuation_paths:
                text_artifacts = [path for path in text_artifacts if path not in recovered_continuation_paths]
            if ambiguous_continuation_paths:
                text_artifacts = [path for path in text_artifacts if path not in ambiguous_continuation_paths]
            if text_artifacts:
                delivered = await send_render_text_artifacts(
                    send_text, text_artifacts, ctx, send_allowed=can_send,
                    on_text_sent=receipt.record_text, notify_incomplete=False,
                    on_delivery_start=receipt.mark_delivery_started,
                )
                receipt.include(delivered)
            await report_incomplete_delivery(send_text, receipt.result, can_send)
            return receipt.result
        except asyncio.CancelledError:
            receipt.result.complete = False
            raise
        finally:
            _retire_continuations(ctx, request_text_artifacts, receipt.result)
            await receipt.flush()


async def deliver_algorithm_reply(
    ctx, answer, image_bytes, continuation, send_image, send_text, can_send,
    record_memory, render_error=None, image_complete=False, record_history=None,
):
    async with reply_delivery_scope(conversation_delivery_key(ctx)):
        receipt = AcceptedReplyReceipt(ctx, answer, record_memory, record_history)

        def record_image():
            if continuation is None or image_complete:
                receipt.record_main(answer)

        try:
            delivery = await send_reply_parts(
                send_image, send_text, image_bytes, continuation, can_send=can_send,
                on_text_sent=receipt.record_main, on_image_sent=record_image,
                image_recovery_text=answer, on_delivery_start=receipt.mark_delivery_started,
            )
            delivery.render_error = render_error
            receipt.include(delivery)
            await report_incomplete_delivery(send_text, receipt.result, can_send)
            return receipt.result
        except asyncio.CancelledError:
            receipt.result.complete = False
            raise
        finally:
            await receipt.flush()
