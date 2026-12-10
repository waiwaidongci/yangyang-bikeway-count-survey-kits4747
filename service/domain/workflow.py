"""Connect measured operation evidence to incident reports and live decisions."""
from . import diagnostics, dispatches, inventory, observations, openings, relabel
from . import counter_kits as rules


def configure(db):
    inventory.configure(db)
    observations.configure(db)
    diagnostics.configure(db)
    dispatches.configure(db)
    openings.configure(db)


def stage(db, data):
    return inventory.stage(db, data, rules.asset)


def record(db, data):
    frame = observations.append(db, data, rules.measurement)
    return diagnostics.report(db, frame, rules.analyze)


def recommend(db, data):
    return dispatches.compose(db, data, rules)


ACTIONS = {
    "stage-counter-boxes": stage,
    "publish-survey-box-catalog": inventory.publish,
    "measure-survey-channel-usage": record,
    "recall-bikeway-count-kits": recommend,
    "release-survey-kit": dispatches.release,
    "inventory-history": inventory.history,
    "diagnose-incidents": diagnostics.review,
    "incident-history": diagnostics.events,
    "compare-invariant-residuals": diagnostics.drift,
    "list-inventory-incidents": diagnostics.open_by_inventory,
    "inventory-count": diagnostics.stocktake,
    "list-measurement-frames": observations.history,
    "list-measurement-streams": observations.streams,
    "inspect-measurements-at": observations.by_time,
    "compare-measurement-frames": observations.difference,
    "inspect-recommendation": dispatches.inspect,
    "inspect-release": dispatches.receipt_detail,
    "list-releases": dispatches.release_history,
    "plan-relabel-inspection": relabel.plan_action,
    "record-box-openings": openings.record,
    "list-box-openings": openings.list_records,
    "preview-calibration-holds": openings.preview_holds,
    **getattr(rules, "ACTIONS", {}),
}

REPLAY_ACTIONS = set()

# Actions that only read committed state: they use a deferred snapshot transaction
# and skip audit/receipt writes so concurrent stocktake readers do not serialize
# on the SQLite write lock.
READ_ACTIONS = frozenset({
    "inventory-history",
    "diagnose-incidents",
    "incident-history",
    "compare-invariant-residuals",
    "list-inventory-incidents",
    "inventory-count",
    "list-measurement-frames",
    "list-measurement-streams",
    "inspect-measurements-at",
    "compare-measurement-frames",
    "inspect-recommendation",
    "inspect-release",
    "list-releases",
    "plan-relabel-inspection",
    "list-box-openings",
    "preview-calibration-holds",
    "inspect-counter-calibration-windows",
})
