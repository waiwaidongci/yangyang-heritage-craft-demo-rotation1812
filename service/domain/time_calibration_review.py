"""Compatibility shim for ``time_calibration_review`` imports."""
from .calibration import *  # noqa: F401,F403
from .calibration import (  # noqa: F401
    ACTION, READ_ACTION, LIST_ACTION, configure, evaluate, review, read_review,
    list_reviews, parse_unit, to_seconds, normalize_sheets, calibrate_batch,
)

time_calibration_review = review
review_time_calibration = review
read_time_calibration_review = read_review
