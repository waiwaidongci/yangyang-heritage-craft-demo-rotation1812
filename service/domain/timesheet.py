"""Compatibility shim for sign-in-sheet (签到表) calibration vocabulary."""
from .calibration import *  # noqa: F401,F403
from .calibration import (  # noqa: F401
    ACTION, configure, evaluate, review, read_review, list_reviews,
    parse_sheet, parse_row, normalize_sheet, normalize_sheets,
    parse_unit, to_seconds, build_anchors, calibrate_batch,
)

calibrate_timesheets = review
review_timesheets = review
read_timesheet = read_review
