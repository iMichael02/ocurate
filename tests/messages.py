import json


def dump(message):

    return json.dumps(message)


def hello(version=2, token="good"):

    return dump({"type": "hello", "version": version, "token": token})


def quadrant_layout():
    """The Passage's four Cells as the four quadrants of the viewport."""

    cells = [{"row": r, "col": c, "x": c * 0.5, "y": r * 0.5, "w": 0.5, "h": 0.5} for r in range(2) for c in range(2)]

    return dump({"type": "layout", "viewport": {"width": 1000, "height": 800}, "cells": cells})


def frame_dict(t, target=None, shift=0.0, eye_centres=False):
    """A valid frame. `shift` moves the iris so features differ between frames."""

    iris = [{"x": 0.62 + shift, "y": 0.41}, {"x": 0.63 + shift, "y": 0.42}, {"x": 0.62 + shift, "y": 0.43},
            {"x": 0.61 + shift, "y": 0.42}] + [{"x": 0.38 + shift, "y": 0.41}, {"x": 0.39 + shift, "y": 0.42},
                                                  {"x": 0.38 + shift, "y": 0.43}, {"x": 0.37 + shift, "y": 0.42}]
    corners = [{"x": 0.66, "y": 0.42}, {"x": 0.58, "y": 0.42}, {"x": 0.62, "y": 0.4}, {"x": 0.62, "y": 0.44},
               {"x": 0.42, "y": 0.42}, {"x": 0.34, "y": 0.42}, {"x": 0.38, "y": 0.4}, {"x": 0.38, "y": 0.44}]
    message = {
        "type": "frame", "t": t, "iris": iris, "eye_corners": corners, "nose": {"x": 0.5, "y": 0.55},
        "matrix": [[0.99, 0.01, -0.02, 1.2], [-0.01, 0.99, 0.03, -0.8], [0.02, -0.03, 0.99, -35.0], [0, 0, 0, 1]],
    }
    if target is not None:
        message["target"] = {"x": target[0], "y": target[1]}
    if eye_centres:
        message["eye_centres"] = [{"x": 0.62, "y": 0.42, "confidence": 0.9}, {"x": 0.38, "y": 0.42, "confidence": 0.9}]

    return message


def frame(t, target=None, **kwargs):

    return dump(frame_dict(t, target, **kwargs))
