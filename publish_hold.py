"""Build the US hold screen and write it only when validation passes."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from hold_screen import build_snapshot, parse_snapshot_bytes, validate_snapshot

OUT = Path(__file__).resolve().parent / "hold_screen.json"


def main() -> int:
    document = build_snapshot()
    previous = None
    previous_path = Path("/tmp/previous_hold_screen.json")
    if previous_path.exists():
        previous, _reason = parse_snapshot_bytes(previous_path.read_bytes())
    test_path = Path(__file__).resolve().parent / "docs" / "中長期選股回測.json"
    if test_path.exists():
        document["test"] = json.loads(test_path.read_text(encoding="utf-8"))
    elif previous and previous.get("test") and not document.get("test"):
        document["test"] = previous["test"]
    ok, reason = validate_snapshot(document)
    if not ok:
        print(f"hold snapshot rejected: {reason}")
        if previous:
            print("kept last good file")
        return 1
    if previous and (previous.get("coverage") or {}).get("liquid", 0) > (document.get("coverage") or {}).get("liquid", 0) * 1.5:
        print("new snapshot coverage collapsed; kept last good file")
        return 0
    OUT.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    counts = {name: len(document["lists"][name]) for name in ("pass", "near", "risk")}
    print(f"wrote {OUT} liquid={document['coverage'].get('liquid')} counts={counts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
