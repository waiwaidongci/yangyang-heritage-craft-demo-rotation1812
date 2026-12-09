"""Compatibility shim for the clock-check (校时) vocabulary."""
from .calibration import *  # noqa: F401,F403
from .calibration import (  # noqa: F401
    ACTION, configure, evaluate, review, read_review, list_reviews,
    parse_unit, parse_clock_text, to_seconds, calibrate_batch,
)

clock_review = review
review_clock = review
clock_check = review
read_clock_review = read_review
