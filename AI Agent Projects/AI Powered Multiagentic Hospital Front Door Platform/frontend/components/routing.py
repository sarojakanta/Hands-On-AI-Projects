"""Redirect routes added in front of a portal (served via ``st.App``).

Each portal lives under its own base path (``--server.baseUrlPath``: ``staff`` or ``enquiry``). These
routes cover the addresses outside it, such as ``http://host:port/`` or ``/login``, and send the visitor
to the portal with a temporary redirect (307). A 307 is not cached by browsers, which matters because
the port can change between runs.
"""
from starlette.requests import Request
from starlette.responses import RedirectResponse
from starlette.routing import Route

from streamlit import config


def _base() -> str:
    path = (config.get_option("server.baseUrlPath") or "").strip("/")
    return f"/{path}" if path else ""


def redirect_routes(targets: dict[str, str]) -> list[Route]:
    """``targets`` maps a path outside the portal to a page path inside it ("" = the portal home)."""

    def make(target: str):
        async def endpoint(request: Request) -> RedirectResponse:
            return RedirectResponse(f"{_base()}/{target}", status_code=307)

        return endpoint

    routes = []
    for path, target in targets.items():
        routes.append(Route(path, make(target), methods=["GET", "HEAD"]))
        if path != "/":
            routes.append(Route(path.rstrip("/") + "/", make(target), methods=["GET", "HEAD"]))
    return routes
