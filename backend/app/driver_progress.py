"""Explicit cab cursor chosen by the driver.

Stored inside the append-only chooser state under ``driverProgress``. It does not
rewrite served or skipped history and it does not replace the frozen plan.
A missing key means revision 0, progress version 0, and no explicit target,
which is how every session written before this field behaves.

``advisedStopOrder`` is the planned stop the last route poll showed the iPad.
``progressVersion`` increases when that advice or the cursor changes. Done and
Skip trust those stored values. They do not ask the chooser again.
"""
from __future__ import annotations

from typing import Optional


class ProgressConflict(Exception):
    """expected_revision does not match the session. No write was applied."""

    def __init__(self, revision: int, target_order):
        self.revision = revision
        self.target_order = target_order
        super().__init__("progress revision conflict")


class OutcomeConflict(ValueError):
    """Done/Skip did not target the stop last shown to the cab.

    Nothing was written. ``current_stop_order`` is the stop the cab should
    resync to, or None when the last poll was not a planned stop.
    """

    def __init__(self, current_stop_order, progress_version: int):
        self.current_stop_order = current_stop_order
        self.progress_version = progress_version
        super().__init__("outcome must target the advised current planned stop")


def _revision(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _order(value) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def normalize(progress) -> dict:
    """JSON-safe cursor. Missing or garbage fields become the empty cursor."""
    raw = progress if isinstance(progress, dict) else {}
    return {
        "revision": _revision(raw.get("revision", 0)),
        "targetOrder": _order(raw.get("targetOrder")),
        "advisedStopOrder": _order(raw.get("advisedStopOrder")),
        "progressVersion": _revision(raw.get("progressVersion", 0)),
    }


def empty_progress() -> dict:
    return normalize(None)


def from_state(state) -> dict:
    """Read driverProgress from a chooser state. Unknown or absent data is revision 0."""
    if not isinstance(state, dict):
        return empty_progress()
    raw = state.get("driverProgress")
    if not isinstance(raw, dict):
        return empty_progress()
    return normalize(raw)


def stamp(progress) -> dict:
    """JSON-safe copy stored on the next chooser state row."""
    return normalize(progress)


def merge_into_advice(advice, progress) -> None:
    """Keep an explicit driver cursor on the chooser row this poll appends.

    School-slack still writes its own choice. This only carries the driver
    cursor forward so a route poll cannot drop it.
    """
    if not isinstance(advice, dict) or not isinstance(advice.get("state"), dict):
        return
    if progress is None:
        return
    advice["state"]["driverProgress"] = stamp(progress)


def first_stop_order(plan):
    """First uploaded stop_order. Snapshot order, not numeric order and not GPS."""
    for stop in plan or []:
        if not isinstance(stop, dict):
            continue
        order = stop.get("stop_order")
        if isinstance(order, int) and not isinstance(order, bool):
            return order
    return None


def plan_stop(plan, stop_order):
    if isinstance(stop_order, bool) or not isinstance(stop_order, int):
        return None
    for stop in plan or []:
        if isinstance(stop, dict) and stop.get("stop_order") == stop_order:
            return stop
    return None


def shown_order(stop) -> Optional[int]:
    """Planned stop_order on a resolved next stop. Events have none."""
    if not isinstance(stop, dict):
        return None
    return _order(stop.get("stop_order"))


def cursor_order(plan, progress) -> Optional[int]:
    """Stop the cab should show: explicit target, else the last advised stop."""
    current = normalize(progress)
    if plan_stop(plan, current["targetOrder"]) is not None:
        return current["targetOrder"]
    if plan_stop(plan, current["advisedStopOrder"]) is not None:
        return current["advisedStopOrder"]
    return None


def accepts_outcome(plan, progress, stop_order) -> bool:
    """True when Done/Skip targets the last advised stop or the explicit target."""
    if plan_stop(plan, stop_order) is None:
        return False
    current = normalize(progress)
    if plan_stop(plan, current["targetOrder"]) is not None and stop_order == current["targetOrder"]:
        return True
    if plan_stop(plan, current["advisedStopOrder"]) is not None and stop_order == current["advisedStopOrder"]:
        return True
    return False


def next_open_after(plan, served, skipped, completed_order) -> Optional[int]:
    """Next open stop after ``completed_order`` in frozen snapshot order.

    Served and skipped stops are not open. Earlier open stops stay where they
    are so a Done cannot jump backward to a drive-by.
    """
    done = set(served or ()) | set(skipped or ())
    passed = False
    for stop in plan or []:
        if not isinstance(stop, dict):
            continue
        order = stop.get("stop_order")
        if isinstance(order, bool) or not isinstance(order, int):
            continue
        if not passed:
            if order == completed_order:
                passed = True
            continue
        if order not in done:
            return order
    return None


def require_revision(progress, expected_revision) -> None:
    current = progress["revision"] if isinstance(progress, dict) else 0
    if isinstance(expected_revision, bool) or not isinstance(expected_revision, int):
        raise ValueError("expected_revision is required")
    if expected_revision != current:
        raise ProgressConflict(current, progress.get("targetOrder") if isinstance(progress, dict) else None)


def bump(progress, target_order) -> dict:
    """Move the cursor and publish that stop as the one the cab is now on."""
    current = normalize(progress)
    target = _order(target_order)
    return {
        "revision": current["revision"] + 1,
        "targetOrder": target,
        "advisedStopOrder": target,
        "progressVersion": current["progressVersion"] + 1,
    }


def remember_advised(progress, stop_order) -> dict:
    """Record the planned stop a route poll is about to show.

    The version changes only when that stop changes, so a repeat poll of the
    same pin does not look like a new cursor.
    """
    current = normalize(progress)
    shown = _order(stop_order)
    if shown != current["advisedStopOrder"]:
        current["advisedStopOrder"] = shown
        current["progressVersion"] += 1
    return current
