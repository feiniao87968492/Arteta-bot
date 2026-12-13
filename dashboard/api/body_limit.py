from fastapi.responses import JSONResponse

from dashboard.api.services.bot_chat_service import MAX_BOT_CHAT_BODY_BYTES


class BotChatBodyLimitMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") != "POST" or scope.get("path") != "/api/bot-chat/messages":
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers", []))
        try:
            declared = int(headers.get(b"content-length", b"0"))
        except ValueError:
            return await JSONResponse({"detail": "invalid content-length"}, status_code=400)(scope, receive, send)
        if declared > MAX_BOT_CHAT_BODY_BYTES:
            return await JSONResponse({"detail": "request body exceeds size limit"}, status_code=413)(scope, receive, send)
        chunks = []
        length = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            length += len(chunk)
            if length > MAX_BOT_CHAT_BODY_BYTES:
                return await JSONResponse({"detail": "request body exceeds size limit"}, status_code=413)(scope, receive, send)
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        body = b"".join(chunks)

        async def bounded_receive():
            nonlocal body
            if body is None:
                return await receive()
            payload = body
            body = None
            return {"type": "http.request", "body": payload, "more_body": False}

        await self.app(scope, bounded_receive, send)
