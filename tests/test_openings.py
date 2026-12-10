"""Late box-opening records drive conservative calibration withholding at borrowing."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import counter_kits, openings
from service.domain.workflow import ACTIONS, READ_ACTIONS, configure
from service.errors import ServiceError

STATION = {"site": "footfall", "hub": "foreshore", "channel": "ch-a", "firmware": "stable",
           "start_at": 1796761200, "end_at": 1796762200}
CRITERIA = {"stream": "lend-round", "request_id": "plan-before",
             "stations": [STATION], "minimum_battery": 60}


class OpeningLedgerTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.app = Application(Path(self.directory.name) / "openings.sqlite3", configure,
                               ACTIONS, read_actions=READ_ACTIONS)
        self.app.dispatch("stage-counter-boxes", {"feed": "kit-sheet", "rows": [
            self.box("XH-01", 90), self.box("XH-02", 80), self.box("XH-03", 70)]})
        self.app.dispatch("publish-survey-box-catalog",
                          {"feed": "kit-sheet", "expected_version": 0, "reason": "r"})
        self.app.dispatch("measure-survey-channel-usage", {
            "stream": "lend-round", "inventory_version": 1, "revision": 1,
            "observed_at": 1796760000,
            "measurements": [{"event": "early-check", "box": "XH-01", "channel": "ch-a",
                              "activity": "count", "site": "pad",
                              "start_at": 1796750000, "end_at": 1796750300, "frames": 60}]})

    @staticmethod
    def box(bid, battery, until=1796770000):
        return {"id": bid, "channels": ["ch-a"], "firmware": "stable", "tested_until": until,
                "battery": battery, "frames_per_minute": 120, "hub": "foreshore"}

    def record(self, record_id, box, calibration=None, **extra):
        data = {"record_id": record_id, "box": box, "opened_at": 1796760500,
                "arrived_at": 1796763000}
        if calibration is not None:
            data["calibration"] = calibration
        data.update(extra)
        return self.app.dispatch("record-box-openings", data)[0]

    def test_calibration_allows_rules(self):
        box = self.box("X", 80)
        self.assertEqual(counter_kits.calibration_allows(box, 1796762200, None), (True, None))
        expired_catalog = self.box("X", 80, until=1796762200)
        self.assertEqual(counter_kits.calibration_allows(expired_catalog, 1796762201, None)[1],
                         "catalog_calibration_expired")
        self.assertEqual(counter_kits.calibration_allows(box, 1796762200,
                          {"calibration_state": "unknown"})[1],
                         "calibration_unverified_after_opening")
        self.assertEqual(counter_kits.calibration_allows(box, 1796762200,
                          {"calibration_state": "expired"})[1],
                         "opening_record_reports_expired")
        ok, reason = counter_kits.calibration_allows(
            box, 1796762200, {"calibration_state": "valid", "calibrated_until": 1796770000})
        self.assertTrue(ok)
        ok, reason = counter_kits.calibration_allows(
            box, 1796762200, {"calibration_state": "valid", "calibrated_until": 1796762200 - 1})
        self.assertFalse(ok)
        self.assertEqual(reason, "opening_calibration_window_too_short")

    def test_late_records_withhold_risky_boxes_others_lend(self):
        before = self.app.dispatch("recall-bikeway-count-kits", CRITERIA)[0]
        self.assertEqual(before["status"], "ready")
        self.assertEqual(before["options"][0]["id"], "XH-01")
        self.assertEqual(before["calibration_holds"], [])

        self.record("open-001", "XH-01", {"state": "unknown"}, old_label="JH-A")
        self.record("open-002", "XH-02", {"state": "expired"})
        self.record("open-003", "XH-03", {"state": "valid", "calibrated_until": 1796770000})

        preview = self.app.dispatch("preview-calibration-holds",
                                    {"stations": [STATION], "minimum_battery": 60})[0]
        self.assertEqual(preview["withheld_count"], 2)
        self.assertEqual({entry["box"] for entry in preview["calibration_holds"]},
                         {"XH-01", "XH-02"})

        after = self.app.dispatch("recall-bikeway-count-kits",
                                  {**CRITERIA, "request_id": "plan-after"})[0]
        self.assertEqual(after["status"], "ready")
        self.assertEqual([option["id"] for option in after["options"]], ["XH-03"])
        self.assertEqual({hold["box"] for hold in after["calibration_holds"]}, {"XH-01", "XH-02"})

        records = self.app.dispatch("list-box-openings", {"box": "XH-01"})[0]
        self.assertEqual([row["record_id"] for row in records["records"]], ["open-001"])

    def test_release_guard_blocks_stale_proposal_then_accepts_correction(self):
        self.app.dispatch("recall-bikeway-count-kits", CRITERIA)[0]
        self.record("open-001", "XH-01", {"state": "unknown"})
        with self.assertRaises(ServiceError) as blocked:
            self.app.dispatch("release-survey-kit", {
                "receipt": "R1", "request_id": "plan-before", "operator": "night",
                "option_id": "XH-01", "released_at": 1796760500})
        self.assertEqual(blocked.exception.status, 409)
        self.assertEqual(blocked.exception.code, "calibration_hold")

        self.record("open-004", "XH-01",
                    {"state": "valid", "calibrated_until": 1796780000},
                    opened_at=1796764000, arrived_at=1796764200)
        receipt = self.app.dispatch("release-survey-kit", {
            "receipt": "R1", "request_id": "plan-before", "operator": "night",
            "option_id": "XH-01", "released_at": 1796760500})[0]
        self.assertEqual(receipt["status"], "released")
        detail = self.app.dispatch("inspect-release", {"receipt": "R1"})[0]
        self.assertEqual(detail["current_validity"], "ready")

    def test_record_id_is_idempotent_but_conflicting_payload_conflicts(self):
        payload = {"record_id": "open-x", "box": "XH-02", "opened_at": 100,
                   "arrived_at": 200, "calibration": {"state": "expired"}}
        first = self.app.dispatch("record-box-openings", payload)[0]
        self.assertFalse(first["replayed"])
        replay = self.app.dispatch("record-box-openings", payload)[0]
        self.assertTrue(replay["replayed"])
        conflict = {**payload, "note": "different note"}
        with self.assertRaises(ServiceError) as failed:
            self.app.dispatch("record-box-openings", conflict)
        self.assertEqual(failed.exception.code, "opening_record_conflict")

    def test_invalid_calibration_payload_is_rejected(self):
        with self.assertRaises(ServiceError) as failed:
            self.app.dispatch("record-box-openings", {
                "record_id": "bad", "box": "XH-01", "opened_at": 100,
                "calibration": {"state": "weird"}})
        self.assertEqual(failed.exception.status, 422)
        with self.assertRaises(ServiceError):
            self.app.dispatch("record-box-openings", {
                "record_id": "bad2", "box": "XH-01", "opened_at": 100,
                "calibration": {"state": "valid"}})  # valid needs calibrated_until

    def test_ledger_module_tables_exist(self):
        with self.app.storage.connection() as db:
            names = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("box_opening_records", names)


if __name__ == "__main__":
    unittest.main()
