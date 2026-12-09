"""Compatibility shim for sign-in sheet calibration imports."""
from .calibration import *  # noqa: F401,F403
from .calibration import (  # noqa: F401
    ACTION, configure, evaluate, review, read_review, list_reviews,
    parse_sheet, parse_row, normalize_sheet, normalize_sheets,
    parse_unit, to_seconds, build_anchors, calibrate_batch,
)

signin_calibration = review
calibrate_signin_sheets = review
review_signin_sheets = review
read_signin_calibration = read_review
