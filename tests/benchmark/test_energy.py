import json

import pytest

from app.config import Settings
from app.passages.passage import build_default_passage
from app.sessions.session_manager import Authenticated, Session
from benchmark.energy import (
    Window, calibration_script, layout_cells, reading_script, summarise, summarise_round, synthetic_frame,
)


@pytest.mark.parametrize("fps", [5, 15, 30])
def test_the_scripted_session_completes(fps):
    """If the service's analysis changes so that the script no longer completes, the benchmark is broken."""

    passage = build_default_passage()
    session = Session(Settings(), lambda token: Authenticated("s", "default", passage))
    cells = layout_cells(passage.num_rows, passage.num_columns)
    frames = 0
    types = []

    def send(message):

        reply = session.receive(json.dumps(message))
        types.extend(m.type for m in reply.messages)
        return reply

    def send_frame(gaze, target=None):

        nonlocal frames
        reply = send(synthetic_frame(gaze, frames * 1000.0 / fps, target))
        frames += 1
        return reply

    send({"type": "hello", "version": 3, "token": "t"})
    send({"type": "layout", "viewport": {"width": 1280, "height": 720}, "cells": cells})

    script = calibration_script(fps)
    replies = [send_frame(*pair) for pair in script]

    for _ in range(round(15 * fps)):
        if any(getattr(m, "outcome", None) for reply in replies for m in reply.messages):
            break
        replies.append(send_frame(*script[-1]))

    send({"type": "calibration_done"})

    for gaze in reading_script(cells, fps, 72):
        send_frame(gaze)

        if session.outcome is not None:
            break

    assert session.outcome.kind == "completed", types
    assert "error" not in types


def test_energy_per_session_subtracts_the_idle_baseline():

    idle = Window(seconds=60, energy_wh=0.1, cpu_wh=0.05)           # 6 W
    load = Window(seconds=120, energy_wh=0.4, cpu_wh=0.3)           # 12 W

    result = summarise_round(idle, load, idle, sessions=10)

    assert result["idle_power_w"] == pytest.approx(6.0)
    assert result["gross_wh_per_session"] == pytest.approx(0.04)
    assert result["marginal_wh_per_session"] == pytest.approx(0.02)
    assert result["noise_wh_per_session"] == 0
    assert result["above_noise"]


def test_a_marginal_energy_within_the_idle_drift_is_flagged():

    before = Window(seconds=60, energy_wh=0.1, cpu_wh=0.05)         # 6 W
    after = Window(seconds=60, energy_wh=0.2, cpu_wh=0.1)           # 12 W
    load = Window(seconds=60, energy_wh=0.16, cpu_wh=0.1)           # 9.6 W

    result = summarise_round(before, load, after, sessions=1)

    assert not result["above_noise"]
    assert not summarise([result])["all_rounds_above_noise"]


def test_summary_takes_the_median_and_converts_to_emissions():

    rounds = [{"marginal_wh_per_session": value, "gross_wh_per_session": value * 2, "above_noise": True}
              for value in (0.01, 0.05, 0.02)]

    summary = summarise(rounds, grid_intensity=50)

    assert summary["marginal_wh_per_session"] == {"median": 0.02, "min": 0.01, "max": 0.05}
    assert summary["marginal_gco2e_per_session"] == pytest.approx(0.001)
    assert summary["gross_gco2e_per_session"] == pytest.approx(0.002)
