"""Build one after-close board and write it only when it passes validation."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from board_snapshot import better_snapshot, parse_snapshot_bytes, snapshot_document, validate_snapshot
from tw_sectors import build_tw_sectors, finalize_institutions


OUT = Path(__file__).resolve().parent / "tw_board.json"


def main() -> int:
    board = finalize_institutions(build_tw_sectors()) or {}
    document = snapshot_document(board)
    ok, reason = validate_snapshot(document)
    if not ok:
        print(f"snapshot rejected: {reason}")
        return 1
    previous = None
    previous_path = Path("/tmp/previous_tw_board.json")
    if previous_path.exists():
        previous, _reason = parse_snapshot_bytes(previous_path.read_bytes())
    elif OUT.exists():
        previous, _reason = parse_snapshot_bytes(OUT.read_bytes())
    chosen = better_snapshot(previous, document)
    if chosen is not document:
        print("kept existing same-date snapshot because the new board is worse")
        if OUT.exists():
            OUT.unlink()
        return 0
    OUT.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    print(f"wrote {OUT} quote_date={document.get('quote_date')} generated_at={document.get('generated_at')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
