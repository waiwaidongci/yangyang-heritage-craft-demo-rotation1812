"""Compatibility shim for the time-calibration review (校时复核).

The canonical implementation lives in :mod:`service.domain.calibration`; this
module re-exports its public API so callers and regression tests can import the
feature under the ``time_calibration`` vocabulary.
"""
from .calibration import *  # noqa: F401,F403
from .calibration import (  # noqa: F401
    ACTION, READ_ACTION, LIST_ACTION, REVIEW_TABLE, CANONICAL_UNIT,
    configure, evaluate, review, read_review, list_reviews,
    parse_unit, to_seconds, parse_clock_text, session_key,
    parse_sheet, parse_row, normalize_sheet, normalize_sheets,
    build_anchors, calibrate_batch, calibrate, calibrate_sheets,
    read_calibration, read_time_calibration,
)
