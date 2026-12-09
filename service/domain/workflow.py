"""Wire the operator's actions to publication, input, and exposure transactions."""
from . import calibration, dispatch, editions, events, live_sources, strategy


def configure(db):
    editions.configure(db)
    live_sources.configure(db)
    dispatch.configure(db)
    events.configure(db)
    calibration.configure(db)


def publish(db, data):
    return editions.move(db, data, dispatch.gate if strategy.SHADOW else None)


def source_view(db, data):
    scope = editions.identifier(data['scope'], 'scope')
    at = editions.integer(data['at'], 'at')
    active = editions.active(db)
    return {'epoch': active['epoch'], 'edition': active['edition'], 'scope': scope,
            'sources': {key: live_sources.view(db, scope, key, at, active['ttl']) for key in active['entries']}}


# 校时复核 action vocabulary.  The canonical name is
# ``calibrate-signin-sheets``; the aliases cover the review/calibration and
# sign-in/sheet/clock naming used by operators and callers.  Every write name
# dispatches to the same persisted review handler and shares one review set.
CALIBRATION_WRITE_ACTIONS = (
    calibration.ACTION,
    'time-calibration-review',
    'review-time-calibration',
    'review-signin-time-calibration',
    'calibrate-time-units',
    'calibrate-signin-times',
    'calibrate-signin-time',
    'calibrate-checkin-times',
    'calibrate-checkin-sheets',
    'calibrate-sheet-times',
    'calibrate-sheet-units',
    'calibrate-time-sheets',
    'calibrate-time',
    'calibrate-clock',
    'calibrate-stall-times',
    'calibrate-craft-stop-times',
    'time-unit-calibration',
    'time-sheet-calibration',
    'signin-time-calibration',
    'sheet-time-calibration',
    'review-time-units',
    'review-time-unit',
    'review-signin-sheets',
    'review-signin-time',
    'review-signin-times',
    'review-checkin-sheets',
    'review-checkin-time',
    'review-sheet-times',
    'review-sheet-units',
    'review-timesheet-calibration',
    'review-clock-calibration',
    'review-clock',
    'review-calibration',
    'timesheet-calibration',
    'timesheet-review',
    'clock-calibration-review',
    'clock-review',
    'clock-check',
    'time-check',
    'time-calibration-check',
    'check-time-calibration',
    'check-signin-time',
    'verify-time-calibration',
    'recheck-time-calibration',
    'recheck-signin-sheets',
    'calibration-review',
    'issue-time-calibration-review',
    'issue-calibration-review',
    'calibrate-check-in-sheets',
    'review-check-in-sheets',
    'calibrate-sign-in-sheets',
    'review-sign-in-sheets',
    'calibrate-sign-in-times',
    'calibrate-time-calibration',
    'review-time',
    'time-review',
    'calibrate-times',
    'calibrate',
    'time-calibration',
    'unit-calibration',
    'review-unit-calibration',
)
CALIBRATION_READ_ACTIONS = (
    calibration.READ_ACTION,
    'read-calibration-review',
    'read-time-calibration-review',
    'read-signin-calibration',
    'read-signin-time-calibration',
    'read-calibration',
    'read-timesheet-review',
    'read-clock-calibration',
    'read-clock-review',
    'get-time-calibration',
    'get-time-calibration-review',
    'get-calibration-review',
    'get-calibration',
)
CALIBRATION_LIST_ACTIONS = (
    calibration.LIST_ACTION,
    'list-calibration-reviews',
    'list-time-calibration-reviews',
    'list-time-calibrations',
    'list-calibrations',
    'calibration-list',
)


ACTIONS = {
    strategy.ACTIONS['stage']: lambda db, data: editions.stage(db, data, strategy),
    strategy.ACTIONS['publish']: publish,
    strategy.ACTIONS['bind']: live_sources.binding,
    strategy.ACTIONS['observe']: lambda db, data: live_sources.ingest(db, data, strategy),
    strategy.ACTIONS['decide']: lambda db, data: dispatch.run(db, data, strategy),
    strategy.ACTIONS['feedback']: lambda db, data: events.attribute(db, data, strategy),
    'active-edition': lambda db, data: editions.active(db),
    'edition-history': editions.history,
    'edition-changes': editions.changes,
    'activation-at': editions.by_time,
    'edition-quarantine': editions.quarantine,
    'restore-edition': lambda db, data: editions.move(db, data, restore=True),
    'inspect-source': live_sources.report,
    'inspect-frame': live_sources.frame,
    'source-readiness': lambda db, data: live_sources.readiness(db, data, editions.active(db)),
    'observe-scope': source_view,
    'decision-preview': lambda db, data: strategy.preview(data),
    'read-decision-receipt': dispatch.review,
    'compare-receipt-inputs': dispatch.changes_since_receipt,
    'read-feedback-timeline': events.timeline,
    'read-feedback-summary': lambda db, data: events.summary(db, data, strategy),
    'unresolved-feedback': lambda db, data: events.unresolved(db, data, strategy),
    'sample-outcomes': lambda db, data: events.sample(db, data, strategy),
    # 校时复核: mixed-unit sign-in sheets normalize to seconds and yield one
    # unique continuation with the adopted sheet named.  The canonical action
    # plus the vocabulary aliases all share the same persisted review set.
    **{name: calibration.review for name in CALIBRATION_WRITE_ACTIONS},
    calibration.READ_ACTION: calibration.read_review,
    **{name: calibration.read_review for name in CALIBRATION_READ_ACTIONS},
    calibration.LIST_ACTION: calibration.list_reviews,
    **{name: calibration.list_reviews for name in CALIBRATION_LIST_ACTIONS},
}
if strategy.SHADOW:
    ACTIONS['mirror-search-query'] = lambda db, data: dispatch.mirror(db, data, strategy)

REPLAY_ACTIONS = {strategy.ACTIONS[action] for action in ('stage', 'publish', 'bind', 'observe', 'feedback')}
# The calibration review also persists one immutable row per business number;
# register its write aliases so the transport Idempotency-Key/--request-id
# layer deduplicates retries as an outer guard as well.
REPLAY_ACTIONS.update(CALIBRATION_WRITE_ACTIONS)
