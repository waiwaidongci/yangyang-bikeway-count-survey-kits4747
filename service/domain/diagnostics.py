"""Turn derived invariant violations into replayable opening and closure events."""
from collections import Counter
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import inventory as inputs, observations


def finding(rule, subject, residual, evidence):
    return {"rule": rule, "subject": subject, "residual": residual, "evidence": evidence}


def signature(item):
    return payload_hash((item["rule"], item["subject"]))


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS invariant_reports (
            stream TEXT NOT NULL, revision INTEGER NOT NULL, results TEXT NOT NULL,
            PRIMARY KEY(stream, revision), FOREIGN KEY(stream, revision) REFERENCES measurement_frames(stream, revision)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS incident_events (
            stream TEXT NOT NULL, revision INTEGER NOT NULL, signature TEXT NOT NULL, event TEXT NOT NULL,
            rule TEXT NOT NULL, subject TEXT NOT NULL, residual INTEGER NOT NULL, evidence TEXT NOT NULL,
            PRIMARY KEY(stream, revision, signature),
            FOREIGN KEY(stream, revision) REFERENCES invariant_reports(stream, revision)
        )
    """)


def report(db, frame, analyze):
    previous = db.execute("SELECT results FROM invariant_reports WHERE stream=? AND revision=?",
                          (frame.stream, frame.revision)).fetchone()
    if previous:
        return json.loads(previous[0])
    inventory = observations.known_inventory(db, frame)
    measurements = analyze(inventory, frame.rows)
    current = {}
    for item in measurements:
        identity = signature(item)
        if identity in current or type(item["residual"]) is not int or item["residual"] <= 0:
            raise RuntimeError("An invariant yielded duplicate or invalid residuals")
        current[identity] = item
    event_records = db.execute("""
        SELECT signature, rule, subject, residual, evidence, event FROM incident_events
        WHERE stream=? AND revision<? ORDER BY revision, signature
    """, (frame.stream, frame.revision))
    outstanding = {}
    for row in event_records:
        if row["event"] == "close":
            outstanding.pop(row["signature"], None)
        else:
            outstanding[row["signature"]] = {"rule": row["rule"], "subject": row["subject"],
                                             "residual": row["residual"], "evidence": json.loads(row["evidence"])}
    changes = []
    for identity in sorted(current.keys() | outstanding.keys()):
        candidate, before = current.get(identity), outstanding.get(identity)
        if candidate is None:
            changes.append((identity, "close", before | {"residual": 0}))
        elif before is None:
            changes.append((identity, "open", candidate))
        elif candidate != before:
            changes.append((identity, "update", candidate))
    tally = Counter(item["rule"] for item in measurements)
    totals = Counter()
    for item in measurements:
        totals[item["rule"]] += item["residual"]
    results = frame.describe() | {"violations": sorted(measurements, key=lambda item: (item["rule"], item["subject"])),
                                  "incident_count": len(current), "counts_by_rule": dict(tally), "residuals_by_rule": dict(totals),
                                  "inventory_count": observations.tally_boxes(inventory, frame.rows),
                                  "opened": sum(action == "open" for _, action, _ in changes),
                                  "closed": sum(action == "close" for _, action, _ in changes),
                                  "updated": sum(action == "update" for _, action, _ in changes)}
    db.execute("INSERT INTO invariant_reports VALUES (?, ?, ?)", (frame.stream, frame.revision, encode(results)))
    db.executemany("INSERT INTO incident_events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   [(frame.stream, frame.revision, identity, action, item["rule"], item["subject"], item["residual"],
                     encode(item["evidence"])) for identity, action, item in changes])
    return results


def get(db, stream, revision):
    row = db.execute("SELECT results FROM invariant_reports WHERE stream=? AND revision=?", (stream, revision)).fetchone()
    if row is None:
        raise ServiceError(404, "diagnosis_unknown", "No diagnostic report for the requested stream revision")
    return json.loads(row[0])


def review(db, data):
    inputs.fields(data, ("stream",), ("revision",))
    stream = inputs.token(data["stream"], "stream")
    revision = data.get("revision")
    if revision is not None:
        revision = inputs.number(revision, "revision", 1, 2**62)
    snapshot = observations.load(db, stream, revision)
    if snapshot is None:
        raise ServiceError(404, "diagnosis_unknown", "Record a measurement frame first")
    return get(db, stream, snapshot.revision)


def events(db, data):
    inputs.fields(data, ("stream",), ("after_revision", "limit", "rule"))
    stream = inputs.token(data["stream"], "stream")
    first = inputs.number(data.get("after_revision", 0), "after_revision", 0, 2**62)
    limit = inputs.number(data.get("limit", 30), "limit", 1, 100)
    rule = inputs.token(data["rule"], "rule") if "rule" in data else None
    rows = db.execute("""
        SELECT revision, event, rule, subject, residual, evidence FROM incident_events
        WHERE stream=? AND revision>? AND (? IS NULL OR rule=? )
        ORDER BY revision DESC, rule, subject LIMIT ?
    """, (stream, first, rule, rule, limit))
    history = [dict(row) | {"evidence": json.loads(row["evidence"])} for row in rows]
    return {"stream": stream, "events": history}


def drift(db, data):
    inputs.fields(data, ("stream", "before", "after"))
    stream = inputs.token(data["stream"], "stream")
    first = inputs.number(data["before"], "before", 1, 2**62)
    last = inputs.number(data["after"], "after", first, 2**62)
    before, after = [get(db, stream, point) for point in (first, last)]
    old, new = before["residuals_by_rule"], after["residuals_by_rule"]
    delta = {rule: new.get(rule, 0) - old.get(rule, 0) for rule in sorted(old.keys() | new.keys())}
    return {"stream": stream, "before": first, "after": last, "residual_delta": delta,
            "changed_rule_count": sum(amount != 0 for amount in delta.values())}


def open_by_inventory(db, data):
    inputs.fields(data, (), ("inventory_version", "limit"))
    limit = inputs.number(data.get("limit", 30), "limit", 1, 100)
    version = inputs.number(data.get("inventory_version", inputs.active(db)["version"]), "inventory_version", 1, 2**62)
    current = observations.streams(db, {"limit": limit, "inventory_version": version})["streams"]
    active = []
    findings = []
    for frame in current:
        report = get(db, frame["stream"], frame["revision"])
        if report["incident_count"]:
            active.append({"stream": frame["stream"], "revision": frame["revision"],
                           "by_rule": report["counts_by_rule"], "incident_count": report["incident_count"]})
        for item in report["violations"]:
            findings.append({"stream": frame["stream"], "revision": frame["revision"], "item": item})
    # The same physical invariant (same rule and subject) reported by several trips
    # is one open inventory issue.  In particular one relabeled new box seen on two
    # runs must not be counted as two unfamiliar boxes.
    distinct = {}
    for entry in findings:
        item = entry["item"]
        key = (item["rule"], item["subject"])
        bucket = distinct.setdefault(key, {"rule": item["rule"], "subject": item["subject"],
                                          "residual": item["residual"], "streams": [],
                                          "revisions": [], "evidence": item["evidence"]})
        bucket["streams"].append(entry["stream"])
        bucket["revisions"].append(entry["revision"])
    unknown_boxes = []
    for bucket in distinct.values():
        if bucket["rule"] == "unknown_box":
            unknown_boxes.append({"box": bucket["subject"], "streams": sorted(set(bucket["streams"])),
                                  "trip_reports": len(bucket["streams"]),
                                  "occurrence_residual": bucket["residual"],
                                  "evidence": bucket["evidence"]})
    unknown_boxes.sort(key=lambda item: item["box"])
    per_stream_total = sum(report["incident_count"] for report in active)
    return {"inventory_version": version, "streams_with_incidents": active,
            "total_open_incidents": len(distinct),
            "per_stream_open_incident_sum": per_stream_total,
            "distinct_open_incidents": len(distinct),
            "unknown_box_count": len(unknown_boxes), "unknown_boxes": unknown_boxes}


def stocktake(db, data):
    """Cross-trip stocktake count for the active (or requested) catalog version."""
    inputs.fields(data, (), ("inventory_version", "limit"))
    limit = inputs.number(data.get("limit", 100), "limit", 1, 100)
    version = inputs.number(data.get("inventory_version", inputs.active(db)["version"]),
                            "inventory_version", 1, 2**62)
    publication = db.execute("SELECT label FROM feed_publications WHERE version=?", (version,)).fetchone()
    if publication is None:
        raise ServiceError(404, "inventory_version_unknown", f"No catalog publication version {version}")
    catalog = {item["id"]: item for item in inputs.rows(db, publication["label"])}
    rows = db.execute("""
        SELECT f.stream AS stream, f.revision AS revision, f.at AS at,
               f.measurements AS measurements, r.results AS results
        FROM measurement_frames f
        LEFT JOIN invariant_reports r ON r.stream = f.stream AND r.revision = f.revision
        WHERE NOT EXISTS (
            SELECT 1 FROM measurement_frames b
            WHERE b.stream = f.stream AND b.revision > f.revision
        ) AND f.inventory_version = ?
        ORDER BY f.at DESC, f.stream ASC LIMIT ?
    """, (version, limit)).fetchall()
    merged = {}
    trips = []
    open_rules = Counter()
    distinct_findings = set()
    for row in rows:
        frame_rows = json.loads(row["measurements"])
        tally = observations.tally_boxes(catalog, frame_rows)
        report = json.loads(row["results"]) if row["results"] else None
        incident_count = report["incident_count"] if report else 0
        trips.append({"stream": row["stream"], "revision": row["revision"], "observed_at": row["at"],
                      "measurement_count": len(frame_rows), "incident_count": incident_count})
        if report:
            open_rules.update(report["counts_by_rule"])
            for item in report["violations"]:
                distinct_findings.add((item["rule"], item["subject"]))
        for box in tally["boxes"]:
            bucket = merged.setdefault(box["id"], {"id": box["id"], "known": box["known"],
                                                 "sightings": 0, "events": [], "channels": set(),
                                                 "trips": set()})
            bucket["sightings"] += box["sightings"]
            bucket["events"].extend(box["events"])
            bucket["channels"].update(box["channels"])
            bucket["trips"].add(row["stream"])
    boxes = []
    unknown_boxes = []
    for box_id in sorted(merged):
        bucket = merged[box_id]
        item = {"id": box_id, "known": bucket["known"], "sightings": bucket["sightings"],
                "events": bucket["events"], "channels": sorted(bucket["channels"]),
                "trips": sorted(bucket["trips"])}
        boxes.append(item)
        if not item["known"]:
            unknown_boxes.append(item)
    return {"inventory_version": version, "catalog_feed": publication["label"],
            "catalog_box_count": len(catalog), "trip_count": len(trips),
            "observed_box_count": len(boxes),
            "known_observed_box_count": sum(box["known"] for box in boxes),
            "unknown_box_count": len(unknown_boxes), "unknown_boxes": unknown_boxes,
            "boxes": boxes, "trips": trips,
            "distinct_open_incidents": len(distinct_findings),
            "open_incidents_by_rule": dict(open_rules)}
