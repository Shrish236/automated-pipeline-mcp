"""Bearer-secret check in front of everything except /health."""

import hmac
import json

from starlette.types import ASGIApp, Receive, Scope, Send

_UNAUTHORIZED = json.dumps({"error": "unauthorized"}).encode()


class BearerAuthMiddleware:
    def __init__(self, app: ASGIApp, secret: str, public_paths: frozenset[str]) -> None:
        self._app = app
        self._secret = secret.encode()
        self._public_paths = public_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in self._public_paths:
            await self._app(scope, receive, send)
            return
        headers = dict(scope["headers"])
        presented = headers.get(b"authorization", b"")
        scheme, _, token = presented.partition(b" ")
        # compare_digest on bytes: constant time, and no error for non-ASCII input.
        if scheme.lower() == b"bearer" and hmac.compare_digest(token.strip(), self._secret):
            await self._app(scope, receive, send)
            return
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"www-authenticate", b"Bearer"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": _UNAUTHORIZED})
