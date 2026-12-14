"""Phase-1 voice coach: server checklist copy, quiet rules, and run storage.

Two checklists only: ``start_of_shift`` (morning) and ``end_of_shift``
(shutdown). The route poll ships the same spoken copy to every driver.
``voice_coach.checklists`` in thresholds.json is the source of truth and is
what ``coach.checklists`` carries. The in-code lists are short placeholders
used when that config is missing or unlawful. ``enabled`` is a per-truck
allowlist (default off) and is not a coached/nominal flag. Grade still lives
only in ``coach.nextStopGrade`` for a coached poll.

Spoken lines pass the iPad banner law (grade.js ``assertBannerLawful``): no
dB, decibel, %, $, sunset, timer, "min left", or "hours left", and no spoken
countdown. Copy is short and friendly.

``DC_OFFICE_KEY`` is never read here. Office reads call ``office_key`` first
and this module does not log request headers.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import uuid
from typing import Optional

from .config import load_thresholds
from .holds import pacific_day
from .no_idle import iso_z

# Banner law, matched to app/src/core/grade.js BANNER_BANNED / assertBannerLawful.
# Comparison is case-insensitive, so "dB" also rejects any "db" substring.
BANNER_BANNED = (
    "dB",
    "decibel",
    "%",
    "$",
    "sunset",
    "timer",
    "min left",
    "hours left",
)
_COUNTDOWN_RE = re.compile(
    r"\b(\d+)\s*[,.\-–—]\s*(\d+)\s*[,.\-–—]\s*(\d+)\b"
)
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

ENV_TRUCKS = "DRIVER_COACH_VOICE_TRUCKS"
MAX_RUNS = 40
MAX_ITEMS = 40

KINDS = (
    "start_of_shift",
    "end_of_shift",
)
STATUSES = ("completed", "partial", "abandoned")
STATES = ("done", "skipped", "auto", "unconfirmed")
VIAS = ("voice", "tap", "auto")

QUIET = {
    "startupSilenceSec": 120,
    "p2PerFiveMin": 1,
    "perHour": 6,
    "perShift": 25,
    "afterNavCueSec": 60,
    "maneuverGuardM": 400,
    "ttlSec": 90,
    "dedupeMin": 30,
    "quietMuteMin": 60,
}


def _item(item_id: str, say: str, label: str) -> dict:
    return {"id": item_id, "say": say, "label": label}


# Fallback only. Replace the real lines in config/thresholds.json voice_coach.checklists.
PLACEHOLDERS = (
    {
        "kind": "start_of_shift",
        "items": (
            _item("morning_placeholder", "Morning check placeholder.", "Morning"),
        ),
    },
    {
        "kind": "end_of_shift",
        "items": (
            _item("shutdown_placeholder", "Shutdown check placeholder.", "Shutdown"),
        ),
    },
)


class ChecklistError(Exception):
    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


def assert_banner_lawful(text: str) -> bool:
    """Raise if spoken or on-screen coach copy breaks the banner law."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("banner law violation: empty copy")
    low = text.lower()
    for banned in BANNER_BANNED:
        if banned.lower() in low:
            raise ValueError(f"banner law violation (banned {banned!r}): {text!r}")
    if "countdown" in low:
        raise ValueError(f"banner law violation (countdown): {text!r}")
    match = _COUNTDOWN_RE.search(text)
    if match:
        numbers = [int(match.group(i)) for i in (1, 2, 3)]
        if numbers[0] > numbers[1] > numbers[2]:
            raise ValueError(f"banner law violation (countdown): {text!r}")
    return True


def _copy_checklists(source) -> list[dict]:
    copied = []
    for checklist in source:
        items = []
        for item in checklist["items"]:
            row = {"id": item["id"], "say": item["say"], "label": item["label"]}
            if item.get("auto") is True:
                row["auto"] = True
            items.append(row)
        copied.append({"kind": checklist["kind"], "items": items})
    return copied


def placeholder_checklists() -> list[dict]:
    """Short stand-in copy used when config is missing or unlawful."""
    return _copy_checklists(PLACEHOLDERS)


def _parse_configured_item(raw) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    item_id = raw.get("id")
    say = raw.get("say")
    label = raw.get("label")
    if not isinstance(item_id, str) or not _ITEM_ID_RE.match(item_id):
        return None
    if not isinstance(say, str) or not isinstance(label, str):
        return None
    say = say.strip()
    label = label.strip()
    try:
        assert_banner_lawful(say)
        assert_banner_lawful(label)
    except ValueError:
        return None
    row = {"id": item_id, "say": say, "label": label}
    if raw.get("auto") is True:
        row["auto"] = True
    return row


def _configured_checklists() -> Optional[list[dict]]:
    """Return the config list when it is a complete lawful pair of kinds.

    Any other shape, including a removed kind, falls through to the placeholders.
    """
    try:
        cfg = load_thresholds().get("voice_coach") or {}
    except Exception:
        return None
    if not isinstance(cfg, dict) or "checklists" not in cfg:
        return None
    raw = cfg.get("checklists")
    if not isinstance(raw, list) or not raw:
        return None
    parsed = []
    seen = set()
    for entry in raw:
        if not isinstance(entry, dict):
            return None
        kind = entry.get("kind")
        if kind not in KINDS or kind in seen:
            return None
        items_raw = entry.get("items")
        if not isinstance(items_raw, list) or not items_raw:
            return None
        items = []
        ids = set()
        for item in items_raw:
            parsed_item = _parse_configured_item(item)
            if parsed_item is None or parsed_item["id"] in ids:
                return None
            ids.add(parsed_item["id"])
            items.append(parsed_item)
        seen.add(kind)
        parsed.append({"kind": kind, "items": items})
    if seen != set(KINDS):
        return None
    return parsed


def checklist_definitions() -> list[dict]:
    """Definitions the route poll ships. Config wins; placeholders are the fallback."""
    configured = _configured_checklists()
    if configured is not None:
        return configured
    return placeholder_checklists()


def _check_placeholders() -> None:
    found = placeholder_checklists()
    seen = set()
    for checklist in found:
        kind = checklist["kind"]
        if kind not in KINDS or kind in seen:
            raise RuntimeError(f"bad checklist kind {kind}")
        seen.add(kind)
        ids = set()
        for item in checklist["items"]:
            assert_banner_lawful(item["say"])
            assert_banner_lawful(item["label"])
            if item["id"] in ids:
                raise RuntimeError(f"duplicate item {item['id']} on {kind}")
            ids.add(item["id"])
    if seen != set(KINDS):
        raise RuntimeError("placeholders must define both checklists")


_check_placeholders()


def _parse_truck_allowlist(raw) -> set[int]:
    if isinstance(raw, str):
        parts = [part.strip() for part in raw.split(",")]
    elif isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        return set()
    found = set()
    for part in parts:
        if isinstance(part, str):
            if not part:
                continue
            try:
                number = int(part)
            except ValueError:
                continue
        elif isinstance(part, bool) or not isinstance(part, int):
            continue
        else:
            number = part
        if number >= 0:
            found.add(number)
    return found


def allowed_trucks() -> set[int]:
    """Trucks that hear the coach. Unset env and no config list means nobody.

    ``DRIVER_COACH_VOICE_TRUCKS`` (comma-separated) wins when the variable is
    present, including when it is empty. Otherwise ``voice_coach.trucks`` in
    thresholds.json is used. A missing key stays off.
    """
    raw = os.environ.get(ENV_TRUCKS)
    if raw is not None:
        return _parse_truck_allowlist(raw)
    try:
        cfg = load_thresholds().get("voice_coach") or {}
    except Exception:
        return set()
    if not isinstance(cfg, dict):
        return set()
    trucks = cfg.get("trucks")
    if trucks is None:
        return set()
    return _parse_truck_allowlist(trucks)


def poll_coach(truck_no: Optional[int] = None) -> dict:
    """Voice-coach object merged onto the route poll. Copy is mode-independent."""
    number = truck_no if isinstance(truck_no, int) and not isinstance(truck_no, bool) else None
    if isinstance(truck_no, int) and not isinstance(truck_no, bool) and truck_no < 0:
        number = None
    return {
        "enabled": number is not None and number in allowed_trucks(),
        "checklists": checklist_definitions(),
        "quiet": dict(QUIET),
    }


def _parse_time(value, field: str, *, required: bool) -> Optional[datetime.datetime]:
    if value is None or value == "":
        if required:
            raise ChecklistError(f"{field} is required")
        return None
    if not isinstance(value, str):
        raise ChecklistError(f"{field} must be an ISO timestamp")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError as exc:
        raise ChecklistError(f"{field} must be an ISO timestamp") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def _parse_item(raw, index: int) -> dict:
    if not isinstance(raw, dict):
        raise ChecklistError(f"items[{index}] must be an object")
    item_id = raw.get("id")
    state = raw.get("state")
    via = raw.get("via")
    if not isinstance(item_id, str) or not _ITEM_ID_RE.match(item_id):
        raise ChecklistError(f"items[{index}].id is invalid")
    if state not in STATES:
        raise ChecklistError(f"items[{index}].state is invalid")
    if via not in VIAS:
        raise ChecklistError(f"items[{index}].via is invalid")
    at = _parse_time(raw.get("at"), f"items[{index}].at", required=False)
    return {"id": item_id, "state": state, "at": iso_z(at) if at else None, "via": via}


def parse_run(raw) -> dict:
    if not isinstance(raw, dict):
        raise ChecklistError("each run must be an object")
    client_run_id = raw.get("client_run_id")
    if not isinstance(client_run_id, str) or not _RUN_ID_RE.match(client_run_id):
        raise ChecklistError("client_run_id is invalid")
    kind = raw.get("kind")
    if kind not in KINDS:
        raise ChecklistError("kind is invalid")
    status = raw.get("status")
    if status not in STATUSES:
        raise ChecklistError("status is invalid")
    started_at = _parse_time(raw.get("started_at"), "started_at", required=True)
    completed_at = _parse_time(raw.get("completed_at"), "completed_at", required=False)
    items = raw.get("items")
    if not isinstance(items, list):
        raise ChecklistError("items must be a list")
    if len(items) > MAX_ITEMS:
        raise ChecklistError("too many items")
    return {
        "client_run_id": client_run_id,
        "kind": kind,
        "status": status,
        "started_at": started_at,
        "completed_at": completed_at,
        "pacific_day": datetime.date.fromisoformat(pacific_day(started_at)),
        "items": [_parse_item(item, i) for i, item in enumerate(items)],
    }


def _lock_session(cur, session_id: str) -> tuple:
    try:
        uuid.UUID(str(session_id))
    except (TypeError, ValueError) as exc:
        raise KeyError(f"unknown session_id: {session_id}") from exc
    cur.execute(
        "SELECT truck_no, driver_id FROM driver_coach_session WHERE session_id = %s FOR UPDATE",
        (session_id,),
    )
    row = cur.fetchone()
    if row is None:
        raise KeyError(f"unknown session_id: {session_id}")
    truck_no, driver_id = row
    if isinstance(truck_no, bool) or not isinstance(truck_no, int):
        raise ChecklistError("session has no truck")
    return truck_no, driver_id


def _insert_run(cur, session_id: str, truck_no: int, driver_id, run: dict) -> dict:
    row_id = str(uuid.uuid4())
    cur.execute(
        """
        INSERT INTO checklist_run (
            id, client_run_id, session_id, truck_no, driver_id, pacific_day,
            kind, started_at, completed_at, status, items
        ) VALUES (
            %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s::jsonb
        )
        ON CONFLICT (client_run_id) DO NOTHING
        RETURNING id::text
        """,
        (
            row_id,
            run["client_run_id"],
            session_id,
            truck_no,
            driver_id,
            run["pacific_day"],
            run["kind"],
            run["started_at"],
            run["completed_at"],
            run["status"],
            json.dumps(run["items"]),
        ),
    )
    inserted = cur.fetchone()
    if inserted is not None:
        return {"client_run_id": run["client_run_id"], "id": inserted[0], "created": True}
    cur.execute(
        "SELECT id::text FROM checklist_run WHERE client_run_id = %s",
        (run["client_run_id"],),
    )
    existing = cur.fetchone()
    if existing is None:
        raise ChecklistError("checklist run was not stored")
    return {"client_run_id": run["client_run_id"], "id": existing[0], "created": False}


def store_runs(cur, session_id: str, runs) -> list[dict]:
    """Insert a batch. A repeated client_run_id returns the original id."""
    if not isinstance(runs, list):
        raise ChecklistError("runs must be a list")
    if len(runs) > MAX_RUNS:
        raise ChecklistError("too many runs")
    parsed = [parse_run(run) for run in runs]
    truck_no, driver_id = _lock_session(cur, session_id)
    return [_insert_run(cur, session_id, truck_no, driver_id, run) for run in parsed]


def _as_items(raw) -> list:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return []
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def summarize(cur, day: str) -> dict:
    """Per-truck runs for one Pacific day. No session id, no office key."""
    parsed = datetime.date.fromisoformat(day)
    cur.execute(
        """
        SELECT id::text, client_run_id, truck_no, driver_id, kind,
               started_at, completed_at, status, items
        FROM checklist_run
        WHERE pacific_day = %s
        ORDER BY truck_no, started_at, client_run_id
        """,
        (parsed,),
    )
    grouped: dict[int, dict] = {}
    for row in cur.fetchall():
        truck_no = int(row[2])
        slot = grouped.get(truck_no)
        if slot is None:
            slot = {"truckNo": truck_no, "runs": [], "skipped": {}}
            grouped[truck_no] = slot
        items = _as_items(row[8])
        for item in items:
            if item.get("state") == "skipped" and isinstance(item.get("id"), str):
                slot["skipped"][item["id"]] = slot["skipped"].get(item["id"], 0) + 1
        driver_id = row[3] if isinstance(row[3], str) and row[3] else None
        slot["runs"].append({
            "id": row[0],
            "clientRunId": row[1],
            "driverId": driver_id,
            "kind": row[4],
            "startedAt": iso_z(row[5]),
            "completedAt": iso_z(row[6]),
            "status": row[7],
            "items": items,
        })
    trucks = []
    for truck_no in sorted(grouped):
        slot = grouped[truck_no]
        runs = slot["runs"]
        completed = sum(1 for run in runs if run["status"] == "completed")
        total = len(runs)
        drivers = sorted({run["driverId"] for run in runs if run["driverId"]})
        skipped = [
            {"id": item_id, "count": slot["skipped"][item_id]}
            for item_id in sorted(slot["skipped"], key=lambda key: (-slot["skipped"][key], key))
        ]
        trucks.append({
            "truckNo": truck_no,
            "driverIds": drivers,
            "runCount": total,
            "completedCount": completed,
            "completionRate": round(completed / total, 4) if total else 0.0,
            "commonlySkipped": skipped,
            "runs": runs,
        })
    return {
        "day": day,
        "timezone": "America/Los_Angeles",
        "trucks": trucks,
    }
