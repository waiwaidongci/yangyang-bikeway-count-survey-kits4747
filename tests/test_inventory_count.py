"""Regression: one relabeled new box on two trips is one unfamiliar box."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain.workflow import ACTIONS, READ_ACTIONS, configure
from service.errors import ServiceError


def build_app():
    directory = TemporaryDirectory()
    app = Application(Path(directory.name) / "stocktake.sqlite3", configure, ACTIONS,
                      read_actions=READ_ACTIONS)
    app.dispatch("stage-counter-boxes", {"feed": "catalog", "rows": [
        {"id": "reader-red", "channels": ["ch-a"], "firmware": "stable",
         "tested_until": 1796770000, "battery": 85, "frames_per_minute": 120,
         "hub": "foreshore"}]})
    app.dispatch("publish-survey-box-catalog",
                {"feed": "catalog", "expected_version": 0, "reason": "test"})
    return app, directory


def trip(app, stream, at, event, box="XH-NEW-9"):
    return app.dispatch("measure-survey-channel-usage", {
        "stream": stream, "inventory_version": 1, "revision": 1, "observed_at": at,
        "measurements": [{"event": event, "box": box, "channel": "ch-a",
                           "activity": "count", "site": "pad",
                           "start_at": at - 600, "end_at": at - 300, "frames": 10}]})[0]


class InventoryCountFixTests(unittest.TestCase):
    def setUp(self):
        self.app, self.directory = build_app()
        self.addCleanup(self.directory.cleanup)

    def test_same_new_box_on_two_trips_counts_once_in_diagnosis(self):
        first = trip(self.app, "trip-morning", 1796760000, "run-morning")
        second = trip(self.app, "trip-evening", 1796764000, "run-evening")
        self.assertEqual(first["incident_count"], 1)
        self.assertEqual(second["incident_count"], 1)
        self.assertEqual(first["counts_by_rule"], {"unknown_box": 1})
        self.assertEqual(first["inventory_count"]["unknown_box_count"], 1)
        violation = first["violations"][0]
        self.assertEqual((violation["rule"], violation["subject"]), ("unknown_box", "XH-NEW-9"))
        self.assertEqual(violation["residual"], 1)

        diagnosed = self.app.dispatch("diagnose-incidents", {"stream": "trip-evening"})[0]
        self.assertEqual(diagnosed["inventory_count"]["unknown_boxes"][0]["id"], "XH-NEW-9")

        rollup = self.app.dispatch("list-inventory-incidents", {})[0]
        self.assertEqual(rollup["per_stream_open_incident_sum"], 2)
        self.assertEqual(rollup["total_open_incidents"], 1)
        self.assertEqual(rollup["distinct_open_incidents"], 1)
        self.assertEqual(rollup["unknown_box_count"], 1)
        unknown = rollup["unknown_boxes"][0]
        self.assertEqual(unknown["box"], "XH-NEW-9")
        self.assertEqual(sorted(unknown["streams"]), ["trip-evening", "trip-morning"])

        stock = self.app.dispatch("inventory-count", {})[0]
        self.assertEqual(stock["catalog_box_count"], 1)
        self.assertEqual(stock["trip_count"], 2)
        self.assertEqual(stock["observed_box_count"], 1)
        self.assertEqual(stock["unknown_box_count"], 1)
        box = stock["unknown_boxes"][0]
        self.assertEqual(box["sightings"], 2)
        self.assertEqual(sorted(box["trips"]), ["trip-evening", "trip-morning"])

    def test_two_runs_of_same_box_inside_one_frame_aggregate(self):
        result = self.app.dispatch("measure-survey-channel-usage", {
            "stream": "same-round", "inventory_version": 1, "revision": 1,
            "observed_at": 1796760000,
            "measurements": [
                {"event": "run-1", "box": "XH-NEW-9", "channel": "ch-a", "activity": "count",
                 "site": "pad", "start_at": 1796759400, "end_at": 1796759700, "frames": 10},
                {"event": "run-2", "box": "XH-NEW-9", "channel": "ch-a", "activity": "count",
                 "site": "pad", "start_at": 1796759800, "end_at": 1796760100, "frames": 10}]})[0]
        self.assertEqual(result["incident_count"], 1)
        finding = result["violations"][0]
        self.assertEqual(finding["subject"], "XH-NEW-9")
        self.assertEqual(finding["residual"], 2)
        self.assertEqual(finding["evidence"]["occurrence_count"], 2)
        self.assertEqual(len(finding["evidence"]["sightings"]), 2)

    def test_four_concurrent_stocktake_reads_return_consistent_counts(self):
        for index in range(12):
            trip(self.app, f"trip-{index:02d}", 1796760000 + index * 1000, f"run-{index}")

        def query(_):
            return self.app.dispatch("inventory-count", {})[0]

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(query, range(80)))
        self.assertEqual({result["unknown_box_count"] for result in results}, {1})
        self.assertEqual({result["trip_count"] for result in results}, {12})
        self.assertTrue(all(result["unknown_boxes"][0]["id"] == "XH-NEW-9" for result in results))

    def test_unknown_inventory_version_is_structured_404(self):
        with self.assertRaises(ServiceError) as failed:
            self.app.dispatch("inventory-count", {"inventory_version": 99})
        self.assertEqual(failed.exception.status, 404)
        self.assertEqual(failed.exception.code, "inventory_version_unknown")


if __name__ == "__main__":
    unittest.main()
