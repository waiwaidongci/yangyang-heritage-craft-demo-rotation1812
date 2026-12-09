"""Compatibility shim for the time-review vocabulary of the calibration feature."""
from .calibration import *  # noqa: F401,F403
from .calibration import (  # noqa: F401
    ACTION, READ_ACTION, configure, evaluate, review, read_review,
    list_reviews, parse_unit, to_seconds, normalize_sheets, calibrate_batch,
)

time_review = review
review_time = review
read_time_review = read_review
list_time_reviews = list_reviews
