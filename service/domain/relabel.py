"""Probabilistic relabel sheet planning: identify every old number by opening boxes.

The relabel sheet (换标单) lists several candidate new-number -> old-number
correspondence tables (几套新旧号对照), each with a probability (各附可能性).
A box's old number is only visible after the box is opened (开盒才看得见旧号).

A policy is an adaptive decision tree: opening a box reveals its true old label
and rules out every candidate table disagreeing at that new label.  ``cap`` is
the hard ceiling on the number of boxes opened for one batch (the night-shift
handover deadline).  For every cap tier we compute the exact *minimum expected*
number of openings among policies that guarantee identification within the cap
(the warehouse keeper's average cost).

The dynamic program is exact: probabilities are kept as :class:`fractions.Fraction`
so the reported averages are rational values rather than floating-point guesses.
"""
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
import json

from ..errors import ServiceError
from . import inventory as fields

INF = float("inf")


@dataclass(frozen=True)
class MappingPlan:
    """One candidate correspondence table with its sheet probability."""

    plan_id: str
    probability: Fraction
    mapping: dict[str, str]  # new label -> old label
    label: str = ""


def _probability(value, name):
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number between 0 and 1")
    if isinstance(value, (int, float, str)):
        try:
            fraction = Fraction(str(value))
        except (ValueError, ZeroDivisionError) as exc:
            raise ValueError(f"{name} must be a probability") from exc
    else:
        raise ValueError(f"{name} must be a probability")
    if fraction < 0:
        raise ValueError(f"{name} must be non-negative")
    return fraction


def _pairs(mapping):
    if isinstance(mapping, dict):
        return [(str(key), str(val)) for key, val in mapping.items()]
    if isinstance(mapping, list):
        pairs = []
        for entry in mapping:
            if isinstance(entry, (list, tuple)) and len(entry) == 2:
                pairs.append((str(entry[0]), str(entry[1])))
            elif isinstance(entry, dict):
                new = entry.get("new") or entry.get("new_label") or entry.get("new_number") \
                    or entry.get("新号") or entry.get("new_id")
                old = entry.get("old") or entry.get("old_label") or entry.get("old_number") \
                    or entry.get("旧号") or entry.get("old_id")
                if new is None or old is None:
                    raise ValueError("Mapping pair needs new and old labels")
                pairs.append((str(new), str(old)))
            else:
                raise ValueError("Mapping entries must be [new, old] pairs or objects")
        return pairs
    raise ValueError("A candidate mapping must be an object or a list of pairs")


def parse_sheet(data):
    """Validate a relabel sheet payload and return a normalized :class:`Sheet`."""
    fields.fields(data, (), ("sheet", "sheet_id", "title", "description", "note",
                             "candidate_maps", "plans", "mappings", "comparisons", "sets",
                             "candidates", "new_labels", "old_labels", "cap_tiers",
                             "selected_cap", "horizon", "deadline"))
    sheet_title = str(data.get("sheet") or data.get("sheet_id") or data.get("title")
                      or "relabel-sheet")
    sheet_note = str(data.get("description") or data.get("note") or "")
    raw_plans = (data.get("candidate_maps") or data.get("plans") or data.get("mappings")
                 or data.get("comparisons") or data.get("sets") or data.get("candidates"))
    if not isinstance(raw_plans, list) or not 1 <= len(raw_plans) <= 64:
        raise ValueError("The sheet needs 1–64 candidate correspondence tables")

    plans, seen_tables = [], {}
    new_labels, old_labels = set(), set()
    total = Fraction(0)
    for index, raw in enumerate(raw_plans, 1):
        if not isinstance(raw, dict):
            raise ValueError(f"Candidate table #{index} must be an object")
        plan_id = raw.get("id") or raw.get("plan_id") or raw.get("name") \
            or raw.get("title") or f"map-{index}"
        plan_id = fields.token(str(plan_id), "candidate map id")
        label = str(raw.get("label") or raw.get("title") or raw.get("description") or plan_id)
        prob_raw = raw.get("probability", raw.get("prob", raw.get("likelihood",
                                                                   raw.get("weight", raw.get("可能性")))))
        probability = _probability(prob_raw if prob_raw is not None else 1, f"probability of {plan_id}")
        pairs = _pairs(raw.get("mapping", raw.get("correspondence", raw.get("pairs", raw.get("对照")))))
        if not pairs:
            raise ValueError(f"Candidate table {plan_id} has no mappings")
        mapping = {}
        for new, old in pairs:
            new = fields.token(new, "new label")
            old = fields.token(old, "old label")
            if new in mapping and mapping[new] != old:
                raise ValueError(f"Candidate table {plan_id} repeats new label {new} with different old label")
            mapping[new] = old
            new_labels.add(new)
            old_labels.add(old)
        if len(set(mapping.values())) != len(mapping):
            raise ValueError(f"Candidate table {plan_id} maps two new labels to the same old label")
        key = tuple(sorted(mapping.items()))
        if key in seen_tables:
            # Identical correspondence tables are the same world; merge their mass.
            merged = plans[seen_tables[key]]
            plans[seen_tables[key]] = MappingPlan(
                merged.plan_id, merged.probability + probability, merged.mapping, merged.label)
        else:
            seen_tables[key] = len(plans)
            plans.append(MappingPlan(plan_id, probability, mapping, label))
        total += probability

    if total == 0:
        raise ValueError("Candidate probabilities must have positive total mass")
    if abs(float(total) - 1.0) > 1e-9 and all(p.probability <= 1 for p in plans):
        # Sheet gave per-table probabilities that do not sum to one: treat them as weights.
        plans = [MappingPlan(p.plan_id, p.probability / total, p.mapping, p.label) for p in plans]
        total = Fraction(1)
    elif total != 1:
        # Exact decimal probabilities summing to e.g. 0.99 are still accepted and
        # renormalized so the expectation is conditional on the listed worlds.
        plans = [MappingPlan(p.plan_id, p.probability / total, p.mapping, p.label) for p in plans]

    declared_new = data.get("new_labels")
    if declared_new is not None:
        if not isinstance(declared_new, list) or not declared_new:
            raise ValueError("new_labels must be a non-empty list")
        declared = {fields.token(str(value), "new label") for value in declared_new}
        if declared != new_labels:
            raise ValueError("Candidate tables must cover exactly the declared new labels")
    declared_old = data.get("old_labels")
    if declared_old is not None:
        if not isinstance(declared_old, list) or not declared_old:
            raise ValueError("old_labels must be a non-empty list")
        declared = {fields.token(str(value), "old label") for value in declared_old}
        if declared != old_labels:
            raise ValueError("Candidate tables must use exactly the declared old labels")

    n = len(new_labels)
    if n > 24:
        raise ValueError("A relabel sheet supports at most 24 new labels per batch")
    if len(plans) > 24:
        raise ValueError("A relabel sheet supports at most 24 candidate correspondence tables")
    boxes = sorted(new_labels)
    for plan in plans:
        if set(plan.mapping) != set(boxes):
            raise ValueError(f"Candidate table {plan.plan_id} must cover every new label")

    tiers = data.get("cap_tiers", data.get("caps"))
    if tiers is None:
        tiers = list(range(1, n + 1))
    if not isinstance(tiers, list) or not tiers:
        raise ValueError("cap_tiers must be a non-empty list of integers")
    cap_list = []
    for tier in tiers:
        if type(tier) is not int or not 1 <= tier <= n:
            raise ValueError(f"Each cap tier must be an integer between 1 and {n}")
        cap_list.append(tier)
    selected = data.get("selected_cap", data.get("chosen_cap"))
    if selected is not None and (type(selected) is not int or selected not in cap_list):
        raise ValueError("selected_cap must be one of cap_tiers")

    return Sheet(name=sheet_title, note=sheet_note, boxes=boxes, old_labels=sorted(old_labels),
                 plans=plans, caps=sorted(set(cap_list)), selected_cap=selected)


@dataclass(frozen=True)
class Sheet:
    name: str
    boxes: list[str]
    old_labels: list[str]
    plans: list[MappingPlan]
    caps: list[int]
    selected_cap: int | None
    note: str = ""

    @property
    def n(self):
        return len(self.boxes)

    @property
    def weights(self):
        return [plan.probability for plan in self.plans]


class Planner:
    """Memoized exact decision-tree DP for one normalized sheet."""

    def __init__(self, sheet: Sheet):
        self.sheet = sheet
        self.box_index = {box: i for i, box in enumerate(sheet.boxes)}
        self.plan_count = len(sheet.plans)
        # table[plan][box] = revealed old label
        self.table = [[plan.mapping[box] for box in sheet.boxes] for plan in sheet.plans]
        self.weights = sheet.weights
        self._worst = self._worst_dp()
        self._expected_cache = {}

    def _groups(self, support, box):
        """Return [(revealed_old, support_mask, mass)] for opening ``box``."""
        groups = {}
        for p in range(self.plan_count):
            if not (support >> p) & 1:
                continue
            old = self.table[p][box]
            mask = groups.get(old, 0) | (1 << p)
            groups[old] = mask
        result = []
        for old, mask in groups.items():
            mass = sum((self.weights[p] for p in range(self.plan_count) if (mask >> p) & 1),
                       Fraction(0))
            result.append((old, mask, mass))
        return sorted(result, key=lambda item: item[0])

    def _worst_dp(self):
        @lru_cache(maxsize=None)
        def worst(support, opened):
            if support & (support - 1) == 0:
                return 0
            best = self.sheet.n + 1
            for b in range(self.sheet.n):
                if (opened >> b) & 1:
                    continue
                depth = 0
                for _, mask, _ in self._groups(support, b):
                    depth = max(depth, 1 + worst(mask, opened | (1 << b)))
                best = min(best, depth)
            return best
        return worst

    def minimum_worst_case(self):
        return self._worst((1 << self.plan_count) - 1, 0)

    def expected_value(self, support, opened, budget):
        """Minimum expected additional openings with ``budget`` openings left.

        Returns ``None`` when no policy can guarantee identification in budget.
        """
        if support & (support - 1) == 0:
            return Fraction(0)
        if budget <= 0:
            return None
        key = (support, opened, budget)
        if key in self._expected_cache:
            return self._expected_cache[key]
        support_mass = sum((self.weights[p] for p in range(self.plan_count) if (support >> p) & 1),
                           Fraction(0))
        best = None
        for b in range(self.sheet.n):
            if (opened >> b) & 1:
                continue
            total = Fraction(1)
            feasible = True
            for _, mask, mass in self._groups(support, b):
                sub = self.expected_value(mask, opened | (1 << b), budget - 1)
                if sub is None:
                    feasible = False
                    break
                total += mass / support_mass * sub
            if feasible and (best is None or total < best):
                best = total
        self._expected_cache[key] = best
        return best

    def choose(self, support, opened, budget):
        """Return the optimal first box and the branch values for a state."""
        if support & (support - 1) == 0:
            return None
        support_mass = sum((self.weights[p] for p in range(self.plan_count) if (support >> p) & 1),
                           Fraction(0))
        candidates = []
        for b in range(self.sheet.n):
            if (opened >> b) & 1:
                continue
            branches = []
            total = Fraction(1)
            feasible = True
            for old, mask, mass in self._groups(support, b):
                sub = self.expected_value(mask, opened | (1 << b), budget - 1)
                if sub is None:
                    feasible = False
                    break
                conditional = mass / support_mass
                total += conditional * sub
                branches.append((old, mask, conditional, sub))
            if feasible:
                # Tie-break: cheaper expectation, then smaller worst-case depth, then id.
                worst_depth = max(1 + (0 if mask & (mask - 1) == 0 else self._worst(mask, opened | (1 << b)))
                                  for _, mask, _, _ in branches)
                candidates.append((total, worst_depth, b, branches))
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], item[1], item[2]))
        total, _, b, branches = candidates[0]
        return {"box_index": b, "expected": total, "branches": branches}

    def policy_tree(self, cap):
        """Build the canonical optimal capped policy as a JSON-safe tree."""
        root_support = (1 << self.plan_count) - 1

        def node(support, opened, budget, node_id, depth):
            if support & (support - 1) == 0:
                plan = self.sheet.plans[support.bit_length() - 1]
                return {"node": node_id, "status": "identified", "identified_plan": plan.plan_id,
                        "identified_label": plan.label,
                        "old_mapping": plan.mapping, "depth": depth}
            choice = self.choose(support, opened, budget)
            if choice is None:
                return {"node": node_id, "status": "infeasible", "depth": depth}
            b = choice["box_index"]
            box = self.sheet.boxes[b]
            branch_nodes = []
            for idx, (old, mask, conditional, _sub) in enumerate(choice["branches"]):
                child_id = f"{node_id}.{idx}"
                child = node(mask, opened | (1 << b), budget - 1, child_id, depth + 1)
                branch_nodes.append({"revealed_old": old, "probability": float(conditional),
                                     "probability_exact": str(conditional), "to": child})
            return {"node": node_id, "status": "open_box", "open_box": box, "depth": depth,
                    "expected_remaining": float(choice["expected"]),
                    "expected_remaining_exact": str(choice["expected"]),
                    "branches": branch_nodes}

        return node(root_support, 0, cap, "n0", 0)

    def tier_report(self, cap):
        value = self.expected_value((1 << self.plan_count) - 1, 0, cap)
        if value is None:
            return {"cap": cap, "feasible": False, "minimum_expected_openings": None,
                    "minimum_expected_openings_exact": None,
                    "guaranteed": False,
                    "reason": "该上限内不存在能保证认清全部对照的查验策略"}
        tree = self.policy_tree(cap)
        worst = max_leaf_depth(tree)
        return {"cap": cap, "feasible": True, "guaranteed": True,
                "minimum_expected_openings": round(float(value), 6),
                "minimum_expected_openings_exact": str(value),
                "worst_case_openings": worst,
                "policy": tree}


def max_leaf_depth(node):
    if node.get("status") == "open_box":
        return 1 + max(max_leaf_depth(branch["to"]) for branch in node["branches"])
    return 0


def checklist(tree):
    """Flatten a policy tree into ordered box-by-box inspection cards."""
    cards = []

    def walk(node, path):
        if node.get("status") == "identified":
            cards.append({"node": node["node"], "kind": "done", "path": path,
                          "identified_plan": node["identified_plan"],
                          "old_mapping": node["old_mapping"]})
            return
        if node.get("status") != "open_box":
            cards.append({"node": node["node"], "kind": "infeasible", "path": path})
            return
        cards.append({"node": node["node"], "kind": "open", "step": len(cards) + 1,
                      "open_box": node["open_box"], "depth": node["depth"],
                      "expected_remaining": node["expected_remaining"],
                      "branches": [{"revealed_old": b["revealed_old"],
                                    "probability": b["probability"],
                                    "to_node": b["to"]["node"],
                                    "then": ("identify:" + b["to"]["identified_plan"]
                                             if b["to"]["status"] == "identified"
                                             else "open:" + b["to"]["open_box"])}
                                   for b in node["branches"]]})
        for branch in node["branches"]:
            walk(branch["to"], path + [{"open_box": node["open_box"],
                                        "revealed_old": branch["revealed_old"]}])

    walk(tree, [])
    return cards


def analyze_sheet(data):
    sheet = parse_sheet(data)
    planner = Planner(sheet)
    k_min = planner.minimum_worst_case()
    tiers = [planner.tier_report(cap) for cap in sheet.caps]
    feasible = [tier for tier in tiers if tier["feasible"]]
    unconstrained = min((tier["minimum_expected_openings"] for tier in feasible), default=None)
    selected_cap = sheet.selected_cap
    selected = next((tier for tier in tiers if tier["cap"] == selected_cap), None) \
        if selected_cap is not None else None
    recommendation = recommend_tier(tiers, k_min, unconstrained)
    if selected is None and recommendation is not None:
        selected = next(tier for tier in tiers if tier["cap"] == recommendation["cap"])
    result = {"sheet": sheet.name, "description": sheet.note, "box_count": sheet.n,
              "candidate_table_count": len(sheet.plans),
              "boxes": sheet.boxes, "old_labels": sheet.old_labels,
              "candidate_maps": [{"id": p.plan_id, "label": p.label, "probability": float(p.probability),
                                  "probability_exact": str(p.probability), "mapping": p.mapping}
                                 for p in sheet.plans],
              "minimum_worst_case_openings": k_min,
              "unconstrained_minimum_expected_openings": unconstrained,
              "tiers": [{k: v for k, v in tier.items() if k != "policy"} for tier in tiers],
              "recommendation": recommendation}
    if selected is not None:
        result["selected_cap"] = selected["cap"]
        result["selected_expected_openings"] = selected["minimum_expected_openings"]
        result["selected_worst_case_openings"] = selected["worst_case_openings"]
        result["policy"] = selected["policy"]
        result["checklist"] = checklist(selected["policy"])
    return result


def recommend_tier(tiers, k_min, unconstrained):
    """Pick the operational tier: tightest guaranteed cap within 0.10 of the best average.

    The night shift needs a hard handover bound; the keeper wants the smallest
    average.  We start from the smallest feasible cap (the strictest deadline)
    and accept the first tier whose expected cost is within 0.10 openings of the
    unconstrained optimum; otherwise we take the expectation-best feasible tier.
    """
    feasible = [tier for tier in tiers if tier["feasible"]]
    if not feasible:
        return None
    best = min(feasible, key=lambda t: t["minimum_expected_openings"])
    for tier in feasible:  # tiers are sorted by cap ascending
        if tier["minimum_expected_openings"] - (unconstrained or 0) <= 0.10 + 1e-9:
            choice = tier
            break
    else:
        choice = best
    return {"cap": choice["cap"], "minimum_expected_openings": choice["minimum_expected_openings"],
            "worst_case_openings": choice["worst_case_openings"],
            "minimum_worst_case_cap": k_min,
            "rationale": ("在保证整批认清的前提下，该上限的平均开盒数已接近无上限最优值，"
                          "同时给出最迟开盒次数，可对齐交班时限。")}


def plan_action(db, data):
    """CLI/HTTP action: compute every cap tier and the chosen inspection policy."""
    return analyze_sheet(data)


def render_markdown(report):
    """Render the computed report as Chinese markdown for the operations dossier."""
    lines = [f"# 换标查验方案：{report['sheet']}", "",
             f"- 待认盒数（新号）：{report['box_count']}",
             f"- 候选新旧号对照套数：{report['candidate_table_count']}",
             f"- 保证整批认清所需的最少最坏开盒数：{report['minimum_worst_case_openings']}",
             f"- 无上限时的最小平均开盒数：{report['unconstrained_minimum_expected_openings']}",
             "", "## 各开盒上限下的最小平均开盒数", "",
             "| 开盒上限 K | 可保证认清 | 最小平均开盒数 | 最坏开盒数 |",
             "| --- | --- | --- | --- |"]
    for tier in report["tiers"]:
        if tier["feasible"]:
            lines.append(f"| {tier['cap']} | 是 | {tier['minimum_expected_openings']:.4f} "
                         f"（{tier['minimum_expected_openings_exact']}） | {tier['worst_case_openings']} |")
        else:
            lines.append(f"| {tier['cap']} | 否 | — | — |")
    rec = report.get("recommendation")
    if rec:
        lines += ["", f"## 建议档位：K={rec['cap']}", "", rec["rationale"], "",
                  f"该档平均最少开 {rec['minimum_expected_openings']:.4f} 盒，"
                  f"任何分支最迟开 {rec['worst_case_openings']} 盒即可认清整批。", ""]
    if "policy" in report:
        lines += ["## 逐盒查验决策树", ""]
        for card in report["checklist"]:
            if card["kind"] == "open":
                branches = "；".join(
                    f"见到旧号 {b['revealed_old']}（条件概率 {b['probability']:.2%}）→ "
                    + (f"确认对照 {b['then'].split(':', 1)[1]}"
                       if b["then"].startswith("identify:")
                       else f"下一步开 {b['then'].split(':', 1)[1]}")
                    for b in card["branches"])
                lines.append(f"- 步骤 {card['step']}（节点 {card['node']}）：开 **{card['open_box']}**。{branches}。")
            elif card["kind"] == "done":
                mapping = "，".join(f"{new}→{old}" for new, old in sorted(card["old_mapping"].items()))
                lines.append(f"- 节点 {card['node']}：确认对照套 **{card['identified_plan']}**（{mapping}），查验结束。")
        lines.append("")
    return "\n".join(lines)


def sheet_from_fixture(path):
    with open(path, "rb") as handle:
        return json.loads(handle.read().decode("utf-8"))
