"""Ledger of box-opening records that arrive late from the relabel inspection.

Opening a relabeled box reveals its old number and records the calibration state
observed at opening.  Records may reach the service after the first borrowing
plan was composed (晚到的开盒记录).  Once booked, the borrowing flow withholds
any box whose calibration can no longer be proven through the station window
(仍可能校准过期); every other box follows the normal assignment path (其余照借).
"""
import json

from ..codec import payload_hash
from ..errors import ServiceError
from . import inventory as inputs


STATES = ("valid", "expired", "unknown")


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS box_opening_records (
            record_id TEXT PRIMARY KEY,
            box TEXT NOT NULL,
            opened_at INTEGER NOT NULL,
            arrived_at INTEGER NOT NULL,
            old_label TEXT,
            calibration_state TEXT NOT NULL DEFAULT 'unknown',
            calibrated_until INTEGER,
            note TEXT NOT NULL DEFAULT '',
            digest TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS box_opening_box_time
        ON box_opening_records(box, arrived_at)
    """)


def _calibration(value):
    if value is None:
        return "unknown", None
    if not isinstance(value, dict):
        raise ValueError("calibration must be an object with state")
    state = value.get("state", "unknown")
    if state not in STATES:
        raise ValueError("calibration.state must be valid, expired or unknown")
    until = value.get("calibrated_until")
    if until is not None:
        until = inputs.timestamp(until, "calibrated_until")
    if state == "valid" and until is None:
        raise ValueError("A valid calibration record needs calibrated_until")
    if state != "valid" and until is not None:
        raise ValueError("calibrated_until is only meaningful for state valid")
    return state, until


def record(db, data):
    inputs.fields(data, ("record_id", "box", "opened_at"),
                  ("arrived_at", "old_label", "calibration", "note"))
    record_id = inputs.token(data["record_id"], "record_id")
    box = inputs.token(data["box"], "box")
    opened_at = inputs.timestamp(data["opened_at"], "opened_at")
    arrived_at = inputs.timestamp(data["arrived_at"], "arrived_at") if "arrived_at" in data else opened_at
    if arrived_at < opened_at:
        raise ValueError("arrived_at cannot precede opened_at")
    old_label = inputs.token(data["old_label"], "old_label") if "old_label" in data else None
    state, calibrated_until = _calibration(data.get("calibration"))
    note = inputs.text(data["note"], "note", 180) if "note" in data else ""
    clean = {"record_id": record_id, "box": box, "opened_at": opened_at, "arrived_at": arrived_at,
             "old_label": old_label, "calibration_state": state,
             "calibrated_until": calibrated_until, "note": note}
    digest = payload_hash(clean)
    previous = db.execute("SELECT digest FROM box_opening_records WHERE record_id=?", (record_id,)).fetchone()
    if previous:
        if previous["digest"] != digest:
            raise ServiceError(409, "opening_record_conflict",
                               "Record identifier already names a different opening record")
        return {"record_id": record_id, "accepted": True, "replayed": True,
                "calibration_state": state, "box": box}
    db.execute("""
        INSERT INTO box_opening_records
            (record_id, box, opened_at, arrived_at, old_label, calibration_state,
             calibrated_until, note, digest)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (record_id, box, opened_at, arrived_at, old_label, state, calibrated_until, note, digest))
    return {"record_id": record_id, "accepted": True, "replayed": False,
            "box": box, "calibration_state": state, "calibrated_until": calibrated_until,
            "arrived_at": arrived_at}


def list_records(db, data):
    inputs.fields(data, (), ("box", "limit", "record_id"))
    limit = inputs.number(data.get("limit", 30), "limit", 1, 100)
    box = inputs.token(data["box"], "box") if "box" in data else None
    rows = db.execute("""
        SELECT record_id, box, opened_at, arrived_at, old_label, calibration_state,
               calibrated_until, note, created_at
        FROM box_opening_records
        WHERE (? IS NULL OR box=?)
        ORDER BY arrived_at DESC, rowid DESC LIMIT ?
    """, (box, box, limit)).fetchall()
    return {"records": [dict(row) for row in rows], "count": len(rows)}


def latest_state(db):
    """Latest posted opening record per box (posting order wins for late records)."""
    rows = db.execute("""
        SELECT r.* FROM box_opening_records r
        JOIN (SELECT box, MAX(rowid) AS max_rowid FROM box_opening_records GROUP BY box) latest
          ON latest.max_rowid = r.rowid
    """).fetchall()
    return {row["box"]: dict(row) for row in rows}


def catalog_for_active(db):
    active = inputs.active(db)
    label_row = db.execute("SELECT label FROM feed_publications WHERE version=?",
                           (active["version"],)).fetchone()
    return active["version"], {item["id"]: item for item in inputs.rows(db, label_row["label"])}


def hold_entries(db, request, state=None, catalog=None):
    """Evaluate the borrowing request against the opening ledger.

    Returns ``(holds, checked)`` where ``holds`` is a list of withheld-box entries
    and ``checked`` is the number of box/station compatibility checks performed.
    """
    from . import counter_kits as rules

    if state is None:
        state = latest_state(db)
    if catalog is None:
        _version, catalog = catalog_for_active(db)
    holds = []
    checked = 0
    for site, station in request["stations"].items():
        for box in catalog.values():
            if box["battery"] < request["minimum_battery"]:
                continue
            if box["hub"] != station["hub"] or station["channel"] not in box["channels"] \
                    or box["firmware"] != station["firmware"]:
                continue
            checked += 1
            allowed, reason = rules.calibration_allows(
                box, station["end_at"], state.get(box["id"]))
            if not allowed and reason in rules.OPENING_HOLD_REASONS:
                record = state.get(box["id"]) or {}
                holds.append({"box": box["id"], "station": site, "reason": reason,
                              "record_id": record.get("record_id"),
                              "calibration_state": record.get("calibration_state"),
                              "calibrated_until": record.get("calibrated_until"),
                              "old_label": record.get("old_label")})
    holds.sort(key=lambda entry: (entry["station"], entry["box"]))
    return holds, checked


def preview_holds(db, data):
    from . import counter_kits as rules

    request = rules.query(data)
    state = latest_state(db)
    version, catalog = catalog_for_active(db)
    holds, checked = hold_entries(db, request, state, catalog)
    return {"inventory_version": version, "checked_compatible_boxes": checked,
            "withheld_count": len({entry["box"] for entry in holds}),
            "calibration_holds": holds,
            "ledger_boxes": sorted(state)}


def guard_release(db, proposal_row, candidate):
    """Block signing a candidate whose boxes the late ledger now withholds."""
    from . import counter_kits as rules, observations

    frame = observations.load(db, proposal_row["stream"], proposal_row["revision"])
    if frame is None:
        return
    catalog = observations.known_inventory(db, frame)
    criteria = json.loads(proposal_row["criteria"])
    stations = criteria["stations"]
    state = latest_state(db)
    for site, box_id in candidate.get("stations", {}).items():
        station = stations.get(site)
        box = catalog.get(box_id)
        if station is None or box is None:
            continue
        allowed, reason = rules.calibration_allows(box, station["end_at"], state.get(box_id))
        if not allowed and reason in rules.OPENING_HOLD_REASONS:
            record = state.get(box_id) or {}
            raise ServiceError(
                409, "calibration_hold",
                f"Box {box_id} is withheld for station {site}: {reason} "
                f"(opening record {record.get('record_id')}, state "
                f"{record.get('calibration_state')})")
