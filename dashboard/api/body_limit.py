import asyncio
import tempfile
import threading

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from dashboard.api.security import require_verified_auth
from dashboard.api.services.bot_chat_service import MAX_BOT_CHAT_BODY_BYTES


MAX_ACTIVE_CHAT_BODIES = 2
BODY_REPLAY_CHUNK_BYTES = 64 * 1024
_ADMISSION_LOCK = threading.Lock()
_ACTIVE_CHAT_BODIES = 0


async def _storage_call(function, *args):
    future = asyncio.get_running_loop().run_in_executor(None, function, *args)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        try:
            await future
        finally:
            raise


class BotChatBodyLimitMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        global _ACTIVE_CHAT_BODIES
        if scope["type"] != "http" or scope.get("method") != "POST" or scope.get("path") != "/api/bot-chat/messages":
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers", []))
        try:
            require_verified_auth(headers.get(b"authorization", b"").decode("latin-1"))
        except HTTPException as exc:
            response = JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)
            return await response(scope, receive, send)
        try:
            declared = int(headers.get(b"content-length", b"0"))
        except ValueError:
            return await JSONResponse({"detail": "invalid content-length"}, status_code=400)(scope, receive, send)
        if declared > MAX_BOT_CHAT_BODY_BYTES:
            return await JSONResponse({"detail": "request body exceeds size limit"}, status_code=413)(scope, receive, send)
        with _ADMISSION_LOCK:
            admitted = _ACTIVE_CHAT_BODIES < MAX_ACTIVE_CHAT_BODIES
            if admitted:
                _ACTIVE_CHAT_BODIES += 1
        if not admitted:
            return await JSONResponse({"detail": "chat upload capacity unavailable"}, status_code=503)(scope, receive, send)
        response_started = False

        async def track_send(message):
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            with tempfile.TemporaryFile() as body:
                await self._buffer_and_dispatch(scope, receive, track_send, body)
        except OSError:
            if response_started:
                raise
            return await JSONResponse({"detail": "chat upload storage unavailable"}, status_code=503)(scope, receive, send)
        finally:
            with _ADMISSION_LOCK:
                _ACTIVE_CHAT_BODIES -= 1

    async def _buffer_and_dispatch(self, scope, receive, send, body):
        length = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            length += len(chunk)
            if length > MAX_BOT_CHAT_BODY_BYTES:
                return await JSONResponse({"detail": "request body exceeds size limit"}, status_code=413)(scope, receive, send)
            await _storage_call(body.write, chunk)
            if not message.get("more_body", False):
                break
        await _storage_call(body.seek, 0)
        remaining = length

        async def bounded_receive():
            nonlocal remaining
            if remaining < 0:
                return await receive()
            payload = await _storage_call(body.read, min(remaining, BODY_REPLAY_CHUNK_BYTES))
            remaining -= len(payload)
            more = remaining > 0
            if not more:
                remaining = -1
            return {"type": "http.request", "body": payload, "more_body": more}

        await self.app(scope, bounded_receive, send)
