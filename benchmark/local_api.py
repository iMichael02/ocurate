"""The shared base of the benchmark's local servers (record.py, browser_timing.py).

Their pages live in the web interface repo (ocurate-fe, benchmark/), so every request is cross-origin. Only the
one configured origin is answered. CORS headers alone would not do: they stop another site from reading a reply,
not from sending a request, so the server also refuses it. See docs/gaze-benchmark.md, "HTTP contract".
"""

from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

DEFAULT_ORIGIN = "http://localhost:5173"
LOCAL_HOSTS = ("localhost", "127.0.0.1")


def parse_origin(text):
    """'http://localhost:5173/' -> 'http://localhost:5173'. Only a page served from this computer is accepted."""

    origin = text.strip().rstrip("/")
    parts = urlsplit(origin)
    port = parts.port             # raises ValueError when the port is not a number in range
    netloc = parts.hostname if port is None else f"{parts.hostname}:{port}"

    if parts.scheme not in ("http", "https") or parts.hostname not in LOCAL_HOSTS \
            or origin != f"{parts.scheme}://{netloc}":
        raise ValueError(f"--origin must look like {DEFAULT_ORIGIN}, on localhost or 127.0.0.1: {text!r}")

    return origin


def create_local_app(origin):
    """A FastAPI app that serves only requests whose `Origin` is `origin`. A request without one is refused."""

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def only_the_frontend(request, call_next):
        if request.headers.get("origin") != origin:
            return JSONResponse({"detail": "origin not allowed"}, status_code=403)
        return await call_next(request)

    # Added last, so it runs first: it answers preflights and puts the CORS headers on the replies.
    app.add_middleware(CORSMiddleware, allow_origins=[origin], allow_methods=["GET", "POST"],
                       allow_headers=["Content-Type"])

    return app


def page_url(origin, page, port, default_port):
    """The address to open for `page`. The server is named in the query only when its port is not the default."""

    query = "" if port == default_port else f"?server=http://localhost:{port}"

    return f"{origin}/benchmark/{page}{query}"
