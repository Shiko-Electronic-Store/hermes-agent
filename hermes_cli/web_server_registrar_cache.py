"""Never cache HTTP responses under the Kanban registrar namespace."""
from starlette._utils import get_route_path
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class RegistrarNoStoreMiddleware:
    """Wrap the dashboard router, including fallback 404, 405 and redirects."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        prefix = "/api/plugins/kanban/decision-registrations"
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = get_route_path(scope)
        if path != prefix and not path.startswith(prefix + "/"):
            await self.app(scope, receive, send)
            return

        async def no_store(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [(key, value) for key, value in message.get("headers", [])
                           if key.lower() != b"cache-control"]
                message = {**message, "headers": [*headers, (b"cache-control", b"no-store")]}
            await send(message)

        await self.app(scope, receive, no_store)