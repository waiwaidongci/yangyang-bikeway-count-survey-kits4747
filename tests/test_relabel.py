"""Exact optimization for the probabilistic relabel inspection sheet."""
import json
from pathlib import Path
import unittest

from service.domain import relabel
from tests import FIXTURE_DIRECTORY


class RelabelSolverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sheet = json.loads((FIXTURE_DIRECTORY / "relabel-sheet.json").read_text(encoding="utf-8"))
        cls.report = relabel.analyze_sheet(cls.sheet)

    def test_committed_sheet_has_the_expected_tier_table(self):
        tiers = {tier["cap"]: tier for tier in self.report["tiers"]}
        self.assertEqual(self.report["box_count"], 7)
        self.assertEqual(self.report["candidate_table_count"], 5)
        self.assertEqual(self.report["minimum_worst_case_openings"], 2)
        self.assertEqual(self.report["unconstrained_minimum_expected_openings"], 1.5)

        self.assertFalse(tiers[1]["feasible"])
        self.assertTrue(tiers[2]["feasible"])
        self.assertEqual(tiers[2]["minimum_expected_openings"], 1.92)
        self.assertEqual(tiers[2]["minimum_expected_openings_exact"], "48/25")
        self.assertEqual(tiers[2]["worst_case_openings"], 2)
        for cap in range(3, 8):
            self.assertTrue(tiers[cap]["feasible"])
            self.assertEqual(tiers[cap]["minimum_expected_openings"], 1.5)
            self.assertEqual(tiers[cap]["minimum_expected_openings_exact"], "3/2")
            self.assertEqual(tiers[cap]["worst_case_openings"], 3)

    def test_recommended_and_selected_tier_is_k3_with_xh04_first(self):
        self.assertEqual(self.report["recommendation"]["cap"], 3)
        self.assertEqual(self.report["selected_cap"], 3)
        self.assertEqual(self.report["selected_expected_openings"], 1.5)
        self.assertEqual(self.report["selected_worst_case_openings"], 3)
        tree = self.report["policy"]
        self.assertEqual(tree["open_box"], "XH-04")
        self.assertEqual(max(relabel.max_leaf_depth(tree), 0), 3)
        # The three root outcomes carry the sheet's 0.55/0.15/0.30 mass.
        root = {branch["revealed_old"]: branch["probability_exact"] for branch in tree["branches"]}
        self.assertEqual(root, {"JH-C": "3/10", "JH-D": "11/20", "JH-E": "3/20"})
        # Leaf opening distribution: 0.70 stop at 1, 0.10 at 2, 0.20 at 3 -> mean 3/2.
        checklist = self.report["checklist"]
        open_cards = [card for card in checklist if card["kind"] == "open"]
        self.assertEqual([card["open_box"] for card in open_cards[:3]],
                         ["XH-04", "XH-01", "XH-05"])

    def test_expected_cost_matches_leaf_distribution(self):
        # K=3 policy leaf-depth probabilities derived from the exact tree.
        tree = self.report["policy"]
        mass_by_depth = {}

        def walk(node, probability):
            if node["status"] == "identified":
                depth = node["depth"]  # tree depth equals openings along the path
                mass_by_depth[depth] = mass_by_depth.get(depth, 0) + probability
                return
            for branch in node["branches"]:
                walk(branch["to"], probability * branch["probability"])

        walk(tree, 1.0)
        expected = sum(depth * mass for depth, mass in mass_by_depth.items())
        self.assertAlmostEqual(expected, 1.5, places=9)
        self.assertAlmostEqual(sum(mass_by_depth.values()), 1.0, places=9)
        self.assertAlmostEqual(mass_by_depth[1], 0.70, places=9)
        self.assertAlmostEqual(mass_by_depth[2], 0.10, places=9)
        self.assertAlmostEqual(mass_by_depth[3], 0.20, places=9)

    def test_tier_values_are_monotone_in_cap(self):
        values = [(tier["cap"], tier["minimum_expected_openings"])
                  for tier in self.report["tiers"] if tier["feasible"]]
        for (_, first), (_, second) in zip(values, values[1:]):
            self.assertLessEqual(second, first + 1e-12)

    def test_markdown_dossier_contains_numbers_and_guide(self):
        markdown = relabel.render_markdown(self.report)
        for needle in ("48/25", "1.5000", "建议档位：K=3", "XH-04", "逐盒查验决策树", "map-base"):
            self.assertIn(needle, markdown)

    def test_single_certain_table_needs_no_openings(self):
        report = relabel.analyze_sheet({
            "sheet": "certain", "new_labels": ["N-1"], "old_labels": ["O-1"],
            "cap_tiers": [1], "selected_cap": 1,
            "candidate_maps": [{"id": "only", "probability": 1,
                                "mapping": {"N-1": "O-1"}}]})
        tier = report["tiers"][0]
        self.assertTrue(tier["feasible"])
        self.assertEqual(tier["minimum_expected_openings"], 0.0)
        self.assertEqual(report["policy"]["status"], "identified")

    def test_one_distinguishing_box_gives_exact_one_opening(self):
        report = relabel.analyze_sheet({
            "sheet": "two", "new_labels": ["N-1", "N-2"], "old_labels": ["O-1", "O-2"],
            "cap_tiers": [1], "selected_cap": 1,
            "candidate_maps": [
                {"id": "A", "probability": 0.6, "mapping": {"N-1": "O-1", "N-2": "O-2"}},
                {"id": "B", "probability": 0.4, "mapping": {"N-1": "O-2", "N-2": "O-1"}}]})
        self.assertEqual(report["minimum_worst_case_openings"], 1)
        self.assertEqual(report["tiers"][0]["minimum_expected_openings"], 1.0)
        self.assertEqual(report["policy"]["open_box"], "N-1")

    def test_tiny_two_level_sheet_matches_hand_computed_value(self):
        data = json.loads((FIXTURE_DIRECTORY / "relabel-demo.json").read_text(encoding="utf-8"))
        sheet_step = next(step for step in data if step["action"] == "plan-relabel-inspection")
        report = relabel.analyze_sheet(sheet_step["data"])
        self.assertFalse(report["tiers"][0]["feasible"])
        self.assertEqual(report["tiers"][1]["minimum_expected_openings"], 1.6)
        self.assertEqual(report["tiers"][1]["minimum_expected_openings_exact"], "8/5")

    def test_invalid_sheets_are_rejected(self):
        with self.assertRaises(ValueError):
            relabel.parse_sheet({"candidate_maps": []})
        with self.assertRaises(ValueError):
            relabel.parse_sheet({"candidate_maps": [
                {"id": "a", "probability": 0.5, "mapping": {"N-1": "O-1"}},
                {"id": "b", "probability": 0.5, "mapping": {"N-1": "O-2", "N-2": "O-2"}}],
                "new_labels": ["N-1", "N-2"], "old_labels": ["O-1", "O-2"]})
        with self.assertRaises(ValueError):
            relabel.parse_sheet({"candidate_maps": [
                {"id": "a", "probability": -0.1, "mapping": {"N-1": "O-1"}}],
                "cap_tiers": [2]})
        with self.assertRaises(ValueError):
            relabel.parse_sheet({"candidate_maps": [
                {"id": "a", "probability": 1, "mapping": {"N-1": "O-1"}}],
                "cap_tiers": [1], "selected_cap": 9})

    def test_action_entrypoint_accepts_sheet(self):
        result = relabel.plan_action(None, self.sheet)
        self.assertEqual(result["selected_cap"], 3)


if __name__ == "__main__":
    unittest.main()
