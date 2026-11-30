"""Energy per completed Session, measured with CodeCarbon (ISO/IEC 21031: the E of SCI, with R = one Session).

Plays scripted Sessions against a running service over its real HTTP and WebSocket API, at the browser's pace,
and measures this machine. Idle windows are measured before and after every load window, so the result
has two figures per completed Session:

- marginal: load energy minus what the idle machine (service and MySQL running) would have used in that time
- gross: all energy CodeCarbon counts during the load window, divided by the Sessions in it

Setup, from the repository root (do not set OCURATE_CALLBACK_URL: the service would report these scripted
results to the web server):

    venv/bin/pip install -r requirements.txt
    docker compose up -d --build --wait
    set -a; . ./.env; set +a
    venv/bin/python -m benchmark.energy --grid-intensity 50 --output energy.json

Run it on the host, not in a container, on mains power, with other programs closed. Real energy readings need
read access to the CPU's RAPL counters (https://docs.codecarbon.io/latest/how-to/enable-rapl/). Without it the
script stops, unless --allow-estimate accepts CodeCarbon's estimate from CPU load, which is only good for checking
that the benchmark runs: it barely rises under a load this light.

Limits:
- CodeCarbon counts the CPU (RAPL), RAM (a modelled constant power, not a reading) and any GPU it detects, not the
  screen, disk or network hardware. The modelled RAM power cancels out of the marginal figure but not the gross one.
- The scripted browser runs on the same machine, so both figures include its energy.
- The Learner's laptop (camera, MediaPipe), the network and manufacturing emissions are not covered.
- The frames are synthetic (a steady, noise-free gaze), so no recording of a person is needed.
- Energy per Session depends on --concurrency, --fps and --reading-seconds: compare runs with equal settings.
"""

import argparse
import asyncio
import json
import os
import platform
import statistics
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, WebSocketException

from app.analysis.calibration import CALIBRATION_POINTS

PROTOCOL_VERSION = 3
VIEWPORT = {"width": 1280, "height": 720}

# Calibration timing of the frontend (ocurate-fe/js/config.js): per dot, untagged while the eyes travel,
# then tagged, then a pause. The last dot stays tagged until the service judges the calibration.
SETTLE_SECONDS = 0.3
TAGGED_SECONDS = 0.9
GAP_SECONDS = 0.25
LAST_DOT_MAX_SECONDS = 15.0

# Extra time the script keeps looking at the last Cell before giving up on a Session.
COMPLETION_GRACE_SECONDS = 5.0
REPLY_TIMEOUT_SECONDS = 15.0


class BenchmarkError(Exception):
    """The run cannot produce a valid figure."""


# --- the scripted Session (pure) ----------------------------------------------

def layout_cells(rows, columns):
    """A centred grid of Cell rectangles, viewport-normalized."""

    width = 0.98 / columns
    height = min(0.17, 0.8 / rows)
    top = 0.5 - rows * height / 2

    return [{"row": row, "col": column, "x": 0.01 + column * width, "y": top + row * height, "w": width, "h": height}
            for row in range(rows) for column in range(columns)]


def synthetic_frame(gaze, t_ms, target=None):
    """A protocol `frame` whose iris position is a linear function of `gaze`, so calibration can learn it."""

    iris, corners, centres = [], [], []

    for cx, cy in ((0.578, 0.560), (0.446, 0.553)):          # left eye, then right eye
        width, height = 0.056, 0.026
        x = round(cx + (gaze[0] - 0.5) * 0.4 * width, 5)
        y = round(cy + (gaze[1] - 0.5) * 0.4 * height, 5)

        iris += [{"x": round(x + dx, 5), "y": round(y + dy, 5)}
                 for dx, dy in ((0.007, 0), (0, -0.007), (-0.007, 0), (0, 0.007))]
        corners += [{"x": round(cx + dx, 5), "y": round(cy + dy, 5)}
                    for dx, dy in ((-width / 2, 0), (width / 2, 0), (0, -height / 2), (0, height / 2))]
        centres.append({"x": x, "y": y, "confidence": 0.9})

    frame = {
        "type": "frame",
        "t": round(t_ms, 1),
        "iris": iris,
        "eye_corners": corners,
        "nose": {"x": 0.51, "y": 0.677},
        "matrix": [[1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0], [0.0, 0.0, 1.0, -32.0], [0.0, 0.0, 0.0, 1.0]],
        "eye_centres": centres,
    }

    if target is not None:
        frame["target"] = {"x": target[0], "y": target[1]}

    return frame


def calibration_script(fps):
    """(gaze, target) per frame for the 16 dots, up to the end of the last dot's usual time. The caller then
    keeps sending the last pair until the service judges the calibration, as the browser does."""

    settle, tagged, gap = (round(seconds * fps) for seconds in (SETTLE_SECONDS, TAGGED_SECONDS, GAP_SECONDS))
    script = []

    for index, point in enumerate(CALIBRATION_POINTS):
        script += [(point, None)] * settle
        script += [(point, point)] * tagged

        if index < len(CALIBRATION_POINTS) - 1:
            script += [(point, None)] * gap

    return script


def reading_script(cells, fps, seconds):
    """The gaze point per frame: each Cell's centre in reading order, for an equal share of `seconds`."""

    count = round(fps * seconds)
    centres = [(c["x"] + c["w"] / 2, c["y"] + c["h"] / 2) for c in cells]

    return [centres[frame * len(centres) // count] for frame in range(count)]


# --- playing it against the service -------------------------------------------

@dataclass
class SessionStats:
    frames: int = 0
    bytes_sent: int = 0          # WebSocket message payloads: no framing, TCP or HTTP overhead
    bytes_received: int = 0


async def play_session(http, ws_url, api_key, passage, fps, reading_seconds):
    """Runs one Session to `completed` and returns its SessionStats, or raises BenchmarkError."""

    response = await http.post("/sessions", json={"passage_id": passage["id"]}, headers={"X-API-Key": api_key})

    if response.status_code != 201:
        raise BenchmarkError(f"POST /sessions answered {response.status_code}: {response.text[:200]}")

    token = response.json()["token"]
    cells = layout_cells(passage["rows"], passage["columns"])
    stats = SessionStats()
    judged, completed = asyncio.Event(), asyncio.Event()
    verdict = {}

    # proxy=None: a system proxy would add hops (and energy) that no Learner's Session has.
    async with connect(ws_url, proxy=None) as socket:

        async def send(message):

            raw = json.dumps(message, separators=(",", ":"))
            await socket.send(raw)
            stats.bytes_sent += len(raw.encode())

        async def receive():

            async for raw in socket:
                stats.bytes_received += len(raw.encode())
                message = json.loads(raw)
                kind = message["type"]

                if kind == "calibration_status" and message.get("outcome"):
                    verdict["calibration"] = message["outcome"]
                    judged.set()
                elif kind == "completed":
                    completed.set()
                elif kind in ("error", "abandoned"):
                    verdict.setdefault("failure", message.get("code") or message.get("reason"))

        reader = asyncio.create_task(receive())
        loop = asyncio.get_running_loop()
        start = loop.time()
        next_at = start

        async def send_frame(gaze, target=None):

            nonlocal next_at
            await asyncio.sleep(max(0.0, next_at - loop.time()))
            next_at += 1.0 / fps
            await send(synthetic_frame(gaze, stats.frames * 1000.0 / fps, target))
            stats.frames += 1

        try:
            await send({"type": "hello", "version": PROTOCOL_VERSION, "token": token})
            await send({"type": "layout", "viewport": VIEWPORT, "cells": cells})

            script = calibration_script(fps)

            for gaze, target in script:
                await send_frame(gaze, target)

            deadline = loop.time() + LAST_DOT_MAX_SECONDS

            while not judged.is_set() and loop.time() < deadline:
                await send_frame(*script[-1])

            if verdict.get("calibration") != "ready":
                raise BenchmarkError(f"calibration did not succeed: {verdict or 'no verdict'}")

            await send({"type": "calibration_done"})
            next_at = loop.time()
            gazes = reading_script(cells, fps, reading_seconds)

            for gaze in gazes:
                if completed.is_set():
                    break
                await send_frame(gaze)

            deadline = loop.time() + COMPLETION_GRACE_SECONDS

            while not completed.is_set() and loop.time() < deadline:
                await send_frame(gazes[-1])

        except ConnectionClosed:
            pass                    # expected once the Session has completed; checked below

        finally:
            # The service closes the socket after `completed`; otherwise leaving this block closes it.
            try:
                await asyncio.wait_for(reader, REPLY_TIMEOUT_SECONDS if completed.is_set() else 1.0)
            except (asyncio.TimeoutError, ConnectionClosed):
                pass

    if not completed.is_set():
        raise BenchmarkError(f"Session did not complete: {verdict.get('failure', 'no completed message')}")

    return stats


async def play_sessions(count, *args):

    return await asyncio.gather(*(play_session(*args) for _ in range(count)))


# --- energy ---------------------------------------------------------------------

@dataclass(frozen=True)
class Window:
    """One tracked stretch of time on this machine."""

    seconds: float
    energy_wh: float
    cpu_wh: float

    @property
    def power_w(self):

        return self.energy_wh * 3600.0 / self.seconds


async def measure(make_tracker, work):
    """Awaits `work` while a CodeCarbon tracker runs. Returns (Window, result of `work`)."""

    tracker = make_tracker()
    tracker.start()

    try:
        result = await work
    finally:
        tracker.stop()

    data = getattr(tracker, "final_emissions_data", None)

    if data is None or data.duration <= 0 or data.energy_consumed <= 0:
        raise BenchmarkError("CodeCarbon returned no energy reading (see its messages above)")

    return Window(data.duration, data.energy_consumed * 1000.0, data.cpu_energy * 1000.0), result


def summarise_round(idle_before, load, idle_after, sessions):
    """Energy per completed Session for one load window and the idle windows around it. `noise_wh` is how
    much the marginal figure moves with the drift between the two idle windows."""

    baseline_w = (idle_before.power_w + idle_after.power_w) / 2
    marginal_wh = load.energy_wh - baseline_w * load.seconds / 3600.0
    noise_wh = abs(idle_before.power_w - idle_after.power_w) / 2 * load.seconds / 3600.0

    return {
        "sessions": sessions,
        "load_seconds": load.seconds,
        "idle_power_w": baseline_w,
        "load_power_w": load.power_w,
        "marginal_wh_per_session": marginal_wh / sessions,
        "gross_wh_per_session": load.energy_wh / sessions,
        "noise_wh_per_session": noise_wh / sessions,
        "above_noise": marginal_wh > noise_wh,
    }


def summarise(rounds, grid_intensity=None):
    """Medians over the rounds, with the range. `grid_intensity` is in gCO2e per kWh."""

    summary = {}

    for key in ("marginal_wh_per_session", "gross_wh_per_session"):
        values = [r[key] for r in rounds]
        summary[key] = {"median": statistics.median(values), "min": min(values), "max": max(values)}

        if grid_intensity is not None:
            name = key.replace("_wh_per_session", "_gco2e_per_session")
            summary[name] = statistics.median(values) / 1000.0 * grid_intensity

    summary["all_rounds_above_noise"] = all(r["above_noise"] for r in rounds)

    return summary


# --- command line ---------------------------------------------------------------

def parse_args(argv=None):

    parser = argparse.ArgumentParser(description="Energy per completed Ocurate Session (CodeCarbon).")
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="running service (default: %(default)s)")
    parser.add_argument("--passage", default="default", help="Passage id (default: %(default)s)")
    parser.add_argument("--concurrency", type=int, default=10, help="Sessions at once (default: %(default)s)")
    parser.add_argument("--rounds", type=int, default=3, help="load windows (default: %(default)s)")
    parser.add_argument("--idle-seconds", type=float, default=60, help="each idle window (default: %(default)s)")
    parser.add_argument("--fps", type=float, default=30, help="frames per second, 5-30 (default: %(default)s)")
    parser.add_argument("--reading-seconds", type=float, default=72, help="reading time (default: %(default)s)")
    parser.add_argument("--country", default="FRA", help="3-letter code for CodeCarbon (default: %(default)s)")
    parser.add_argument("--grid-intensity", type=float, help="gCO2e/kWh; adds emissions to the summary")
    parser.add_argument("--allow-estimate", action="store_true", help="run without RAPL access (estimates only)")
    parser.add_argument("--output", help="also write settings and results to this JSON file")
    args = parser.parse_args(argv)

    if not 5 <= args.fps <= 30:
        parser.error("--fps must be between 5 and 30")
    if args.concurrency < 1 or args.rounds < 1 or args.idle_seconds < 5 or args.reading_seconds < 10:
        parser.error("need --concurrency and --rounds >= 1, --idle-seconds >= 5, --reading-seconds >= 10")

    return args


async def run(args):

    try:
        import codecarbon
        from codecarbon import OfflineEmissionsTracker
        from codecarbon.core.cpu import is_rapl_available
    except ImportError:
        raise BenchmarkError("CodeCarbon is missing: pip install -r requirements.txt") from None

    api_key = os.environ.get("OCURATE_API_KEY")

    if not api_key:
        raise BenchmarkError("OCURATE_API_KEY is not set")

    measured = is_rapl_available()

    if not measured and not args.allow_estimate:
        raise BenchmarkError("the RAPL energy counters are not readable, so CodeCarbon would only estimate. "
                             "Grant access (see this file's docstring) or pass --allow-estimate.")

    def make_tracker():

        return OfflineEmissionsTracker(country_iso_code=args.country, tracking_mode="machine", measure_power_secs=1,
                                       output_methods=[], log_level="error")       # nothing saved or uploaded

    ws_url = args.url.rstrip("/").replace("http", "ws", 1) + "/ws"

    async with httpx.AsyncClient(base_url=args.url, timeout=REPLY_TIMEOUT_SECONDS, trust_env=False) as http:
        response = await http.get(f"/passages/{args.passage}")

        if response.status_code != 200:
            raise BenchmarkError(f"GET /passages/{args.passage} answered {response.status_code}")

        session = (http, ws_url, api_key, response.json(), args.fps, args.reading_seconds)

        print("Warm-up Session (not measured)...", flush=True)
        started = time.monotonic()
        await play_session(*session)
        one = time.monotonic() - started
        total = args.rounds * one + (args.rounds + 1) * args.idle_seconds
        print(f"One Session took {one:.0f} s. Measuring for about {total / 60:.0f} min; "
              "leave the machine alone.", flush=True)

        idle, _ = await measure(make_tracker, asyncio.sleep(args.idle_seconds))
        rounds, windows = [], [idle]

        for number in range(1, args.rounds + 1):
            load, stats = await measure(make_tracker, play_sessions(args.concurrency, *session))
            after, _ = await measure(make_tracker, asyncio.sleep(args.idle_seconds))

            result = summarise_round(idle, load, after, len(stats))
            result["frames_per_session"] = statistics.mean(s.frames for s in stats)
            result["bytes_sent_per_session"] = statistics.mean(s.bytes_sent for s in stats)
            result["bytes_received_per_session"] = statistics.mean(s.bytes_received for s in stats)
            rounds.append(result)
            windows += [load, after]
            idle = after

            print(f"Round {number}: idle {result['idle_power_w']:.1f} W, load {result['load_power_w']:.1f} W, "
                  f"marginal {result['marginal_wh_per_session'] * 1000:.2f} mWh/Session", flush=True)

    return {
        "measured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "cpu_energy_source": "rapl" if measured else "estimate",
        "codecarbon_version": codecarbon.__version__,
        "platform": platform.platform(),
        "settings": {key: value for key, value in vars(args).items() if key != "output"},
        "summary": summarise(rounds, args.grid_intensity),
        "rounds": rounds,
        "windows": [asdict(window) for window in windows],      # idle, load, idle, load, ..., idle
    }


def report(results):

    summary, rounds = results["summary"], results["rounds"]
    estimate = results["cpu_energy_source"] != "rapl"

    print("\nEnergy per completed Session (this machine, scripted browser included)"
          + (" - ESTIMATED from CPU load, not measured" if estimate else ""))

    for label, kind in (("marginal", "marginal"), ("gross", "gross")):
        value = summary[f"{kind}_wh_per_session"]
        line = (f"  {label:8} {value['median'] * 1000:9.2f} mWh   "
                f"(range {value['min'] * 1000:.2f} to {value['max'] * 1000:.2f})")
        emissions = summary.get(f"{kind}_gco2e_per_session")

        if emissions is not None:
            line += f"   {emissions * 1000:.3f} mgCO2e"

        print(line)

    print(f"  sent     {statistics.mean(r['bytes_sent_per_session'] for r in rounds) / 1e6:9.2f} MB "
          f"in {statistics.mean(r['frames_per_session'] for r in rounds):.0f} frames")

    if estimate:
        print("  WARNING: the estimate barely rises under light load, so the marginal figure is not usable and the "
              "gross one is mostly an assumed idle power. Use these runs only to check that the benchmark works.")
    elif not summary["all_rounds_above_noise"]:
        print("  WARNING: in at least one round the marginal energy is within the idle drift. Do not quote it; "
              "raise --concurrency or --idle-seconds and close other programs.")


def main(argv=None):

    args = parse_args(argv)

    try:
        results = asyncio.run(run(args))
    except (BenchmarkError, httpx.HTTPError, WebSocketException, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    report(results)

    if args.output:
        with open(args.output, "w") as file:
            json.dump(results, file, indent=2)
        print(f"  written to {args.output}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
