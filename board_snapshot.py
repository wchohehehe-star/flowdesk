"""Validate and compare published Taiwan board snapshots."""

from __future__ import annotations

import json
from datetime import datetime

from common import TW_TZ

MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024
SCHEMA_VERSION = 1
REQUIRED_KEYS = (
    "schema",
    "quote_date",
    "quote_time",
    "generated_at",
    "status",
    "rankings_valid",
    "coverage",
    "sectors",
    "has_institutions",
    "institutions_listed",
    "institutions_otc",
)


def snapshot_document(board: dict) -> dict:
    payload = dict(board)
    payload["schema"] = SCHEMA_VERSION
    payload["published_at"] = datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S")
    return payload


def _coverage_received(payload: dict | None) -> int:
    if not payload:
        return 0
    return int((payload.get("coverage") or {}).get("received") or 0)


def validate_snapshot(payload: object, raw_size: int | None = None) -> tuple[bool, str]:
    if raw_size is not None and raw_size > MAX_SNAPSHOT_BYTES:
        return False, "快照檔太大"
    if not isinstance(payload, dict):
        return False, "快照不是物件"
    if payload.get("schema") != SCHEMA_VERSION:
        return False, "快照格式不符"
    for key in REQUIRED_KEYS:
        if key not in payload:
            return False, f"快照缺少 {key}"
    if payload.get("status") != "ready":
        return False, "快照還不是完成的看板"
    if payload.get("rankings_valid") is not True:
        return False, "快照排名不可信"
    coverage = payload.get("coverage")
    if not isinstance(coverage, dict) or coverage.get("trustworthy") is not True:
        return False, "快照覆蓋不足"
    if not isinstance(payload.get("sectors"), list) or not payload.get("sectors"):
        return False, "快照沒有族群"
    if not isinstance(payload.get("quote_date"), str) or len(payload.get("quote_date") or "") != 10:
        return False, "快照日期不符"
    if not isinstance(payload.get("generated_at"), str) or not payload.get("generated_at"):
        return False, "快照時間不符"
    if payload.get("has_institutions") is not True or payload.get("institutions_listed") is not True or payload.get("institutions_otc") is not True:
        return False, "法人市場還沒有完整且誠實標示"
    for sector in payload.get("sectors") or []:
        if not isinstance(sector, dict):
            return False, "族群資料不符"
        if sector.get("inst_value") is None:
            return False, "法人標成完整，但族群合計是空的"
    return True, ""


def snapshot_quality(payload: dict | None) -> tuple:
    if not payload:
        return (0, 0, 0, 0)
    coverage = payload.get("coverage") or {}
    return (
        1 if payload.get("has_institutions") is True else 0,
        1 if coverage.get("trustworthy") is True else 0,
        1 if coverage.get("otc_source") == "official_close" else 0,
        _coverage_received(payload),
        1 if payload.get("status") == "ready" else 0,
    )


def better_snapshot(current: dict | None, incoming: dict | None) -> dict | None:
    """Keep the better same-date snapshot. A newer date may replace an older one."""
    if not incoming:
        return current
    if not current:
        return incoming
    if (incoming.get("quote_date") or "") > (current.get("quote_date") or ""):
        return incoming
    if (incoming.get("quote_date") or "") < (current.get("quote_date") or ""):
        return current
    incoming_quality = snapshot_quality(incoming)
    current_quality = snapshot_quality(current)
    if incoming_quality > current_quality:
        return incoming
    if incoming_quality < current_quality:
        return current
    if (incoming.get("generated_at") or "") > (current.get("generated_at") or ""):
        return incoming
    return current


def parse_snapshot_bytes(raw: bytes) -> tuple[dict | None, str]:
    if len(raw) > MAX_SNAPSHOT_BYTES:
        return None, "快照檔太大"
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        return None, "快照不是有效的 JSON"
    ok, reason = validate_snapshot(payload, len(raw))
    if not ok:
        return None, reason
    return payload, ""


def prepare_snapshot_board(payload: dict, today: str, market_open: bool) -> dict:
    board = dict(payload)
    board["live"] = False
    board["from_snapshot"] = True
    board["snapshot_quote_date"] = payload.get("quote_date")
    board["snapshot_generated_at"] = payload.get("generated_at")
    board["status"] = "ready"
    notes = list(board.get("notes") or [])
    stamp = f"快照資料日 {payload.get('quote_date')}，產生時間 {payload.get('generated_at')}。"
    if stamp not in notes:
        notes.insert(0, stamp)
    if payload.get("quote_date") != today:
        notes.insert(1, f"這不是今天的盤，目前顯示 {payload.get('quote_date')} 的收盤資料，背景正在更新。")
        board["snapshot_stale"] = True
    elif market_open:
        notes.insert(1, "現在是盤中。這份是先前收盤快照，不是即時行情，背景正在更新。")
        board["snapshot_stale"] = True
    else:
        board["snapshot_stale"] = False
    board["notes"] = notes
    board["refreshing"] = True
    return board
