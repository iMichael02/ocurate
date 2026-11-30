"""Measures the browser's per-frame cost for REQ-03: the frontend's own `detect()` without and with eye centres.

    venv/bin/python -m benchmark.browser_timing
    # serve ocurate-fe (npm run dev), open http://localhost:5173/benchmark/timing.html in the browser and on the
    # machine the client will use, enable the camera, start

This is the server half; the page is in the web interface repo (ocurate-fe, benchmark/timing.html). The page needs a real face in view, because the cost depends on it. It runs the frontend's `detect()` at the
frontend's frame rate cap, alternating frames without and with eye centres so drift hits both equally, and posts
a summary of timings (numbers only) to this server, which prints it as one JSON line. Nothing else is sent,
stored or logged: no landmarks, no images, no frames. Listens on 127.0.0.1 only and answers only the frontend's
origin (`--origin`). Dev tool, not part of the service.
"""

import argparse
import json
import math

import uvicorn
from fastapi import HTTPException, Request

from benchmark.local_api import DEFAULT_ORIGIN, create_local_app, page_url, parse_origin

DEFAULT_PORT = 8766
GROUPS = ("without_centres", "with_centres")
FIELDS = ("n", "median_ms", "p95_ms", "mean_ms")
MAX_BODY_BYTES = 16 * 1024


def validate_summary(data):
    """The summary the page posts, checked to be only numbers and short strings. Raises ValueError otherwise."""

    if not isinstance(data, dict):
        raise ValueError("summary must be an object")

    for group in GROUPS:
        entry = data.get(group)
        if not isinstance(entry, dict) or set(entry) != set(FIELDS):
            raise ValueError(f"{group} needs exactly {FIELDS}")
        if not all(isinstance(entry[f], (int, float)) and not isinstance(entry[f], bool) and math.isfinite(entry[f])
                   for f in FIELDS):
            raise ValueError(f"{group} must be finite numbers")

    for name in ("no_face", "frames", "achieved_fps"):
        if not isinstance(data.get(name), (int, float)) or isinstance(data.get(name), bool) \
                or not math.isfinite(data[name]):
            raise ValueError(f"{name} must be a finite number")

    for name in ("user_agent", "cores"):
        if name in data and not isinstance(data[name], (str, int)):
            raise ValueError(f"{name} must be a string or number")

    return {**{k: data[k] for k in (*GROUPS, "no_face", "frames", "achieved_fps")},
            "user_agent": str(data.get("user_agent", ""))[:200], "cores": data.get("cores")}


def create_app(report=print, origin=DEFAULT_ORIGIN):
    """The timing server. `report` receives each validated summary (it prints a JSON line by default)."""

    app = create_local_app(origin)

    @app.post("/result")
    async def result(request: Request):
        if request.headers.get("content-type", "").split(";")[0] != "application/json":
            raise HTTPException(415)
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY_BYTES:
                raise HTTPException(413)
        try:
            summary = validate_summary(json.loads(body))
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        report(json.dumps({"timing": summary}))
        return {"ok": True}

    return app


def main(argv=None):

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--origin", default=DEFAULT_ORIGIN,
                        help=f"where the frontend is served from (default: {DEFAULT_ORIGIN})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args(argv)

    try:
        origin = parse_origin(args.origin)
    except ValueError as error:
        raise SystemExit(str(error)) from None

    print("Serve the frontend (npm run dev in ocurate-fe), then open this in the browser the client will use:")
    print(f"  {page_url(origin, 'timing.html', args.port, DEFAULT_PORT)}", flush=True)
    uvicorn.run(create_app(report=lambda line: print(line, flush=True), origin=origin), host="127.0.0.1",
                port=args.port, access_log=False, log_level="warning")


if __name__ == "__main__":
    main()
