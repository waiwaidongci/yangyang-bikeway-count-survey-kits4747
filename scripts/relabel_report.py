#!/usr/bin/env python3
"""Print the Chinese inspection dossier (tier table + policy tree) for a relabel sheet.

Defaults to the committed batch sheet; pass another sheet JSON path as argv[1].
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from service.domain.relabel import analyze_sheet, render_markdown  # noqa: E402


def main():
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "fixtures" / "relabel-sheet.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    report = analyze_sheet(data)
    print(render_markdown(report))


if __name__ == "__main__":
    main()
